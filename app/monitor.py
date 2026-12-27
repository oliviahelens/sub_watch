"""Watch licenses: take snapshots, find changes, confirm them, and queue alerts.

Nothing here sends email directly, and every function takes `now`, so a run can be repeated
or replayed. The path of an alert is:

    pending    a snapshot differs from what the customer knows (the baseline)
    confirmed  a later snapshot, from newer state data, shows the same thing
    emailed    queued to the customer
    dropped    the change went away before it was confirmed
"""
import asyncio
import hashlib
import json
import logging
from datetime import timedelta, timezone

from . import changes, feed, outbox, status

log = logging.getLogger(__name__)
MONITORED = ("trialing", "active", "past_due")   # Stripe is still retrying a past_due card
MAX_WATCHED = 50
CONFIRM_AFTER = timedelta(hours=1)
HOLD_SHARE, HOLD_MINIMUM = 0.05, 3
TOTALS_SWING = 0.02
DATASETS = {"license": feed.GENERAL, "insurance": feed.INSURANCE, "bond": feed.BOND}
NOUNS = {"insurance": "policy", "bond": "bond"}


class CheckFailed(Exception):
    """The state's data could not be read or trusted."""


# --- reading ---------------------------------------------------------------

def read_state(numbers, now):
    """Rows and records for each license. All three datasets must be good, or none is used."""
    errors = []
    tables = asyncio.run(feed.fetch(numbers, errors=errors))
    if None in tables:
        raise CheckFailed("The state's data could not be read. " + " | ".join(errors))
    oldest = min(t.refreshed_at for t in tables)
    if now - oldest > feed.STALE_AFTER:
        raise CheckFailed(f"The state has not refreshed its data since {oldest:%Y-%m-%d %H:%M} Pacific.")
    return feed.build_report(numbers, *tables, now), tables


def _versions(tables):
    return {part: t.refreshed_at.astimezone(timezone.utc).isoformat() for part, t in zip(changes.PARTS, tables)}


def save_snapshots(c, report, tables, now):
    """Append one snapshot per license. Returns them by license number."""
    versions = _versions(tables)
    before = latest(c, [r.license_number for r in report.rows])
    today, saved = now.astimezone(feed.PACIFIC).date(), {}
    for row in report.rows:
        number = row.license_number
        records = {part: list(t.rows.get(number, [])) for part, t in zip(changes.PARTS, tables)}
        license_row = records["license"][0] if len(records["license"]) == 1 else None
        found = {"license": row.license}
        for part, noun in NOUNS.items():
            found[part] = getattr(row, part)
            if last := before.get(number):
                found[part] = status.remember(found[part], last["statuses"][part], last["records"][part], _day(last),
                                              records[part], license_row, today, noun)
        saved[number] = _decode(c.execute(
            "insert into snapshots (license_number, taken_at, versions, statuses, records) values (%s, %s, %s, %s, %s) returning *",
            (number, now, json.dumps(versions), json.dumps({k: status.to_json(v) for k, v in found.items()}),
             json.dumps(records))).fetchone())
    return saved


def _day(snapshot):
    return snapshot["taken_at"].astimezone(feed.PACIFIC).date()


def _decode(snapshot):
    snapshot["statuses"] = {k: status.from_json(v) for k, v in snapshot["statuses"].items()}
    return snapshot


def latest(c, numbers):
    rows = c.execute("""select distinct on (license_number) * from snapshots
                        where license_number = any(%s) order by license_number, id desc""", (list(numbers),))
    return {r["license_number"]: _decode(r) for r in rows}


def snapshots(c, ids):
    return {r["id"]: _decode(r) for r in c.execute("select * from snapshots where id = any(%s)", (list(ids),))}


# --- the watch list ----------------------------------------------------------

def watched(c, customer_id):
    return c.execute("""select * from watched_licenses where customer_id = %s and removed_at is null
                        order by id""", (customer_id,)).fetchall()


def add(connect, customer_id, numbers, now):
    """Start watching. Returns (added, not found, over the limit)."""
    with connect() as c:
        have = {w["license_number"] for w in watched(c, customer_id)}
    numbers = [n for n in numbers if n not in have]
    if not numbers:
        return [], [], []
    try:
        report, tables = read_state(numbers, now)
    except CheckFailed as error:
        log.warning("adding without a first check: %s", error)
        report = None       # the next daily check becomes the baseline
    missing = [r.license_number for r in report.rows if r.license.state == status.NOT_FOUND] if report else []
    with connect() as c:
        c.execute("select id from customers where id = %s for update", (customer_id,))
        have = {w["license_number"] for w in watched(c, customer_id)}
        wanted = [n for n in numbers if n not in missing and n not in have]
        room = max(MAX_WATCHED - len(have), 0)
        added, over = wanted[:room], wanted[room:]
        first = {}
        if report and added:
            report.rows = [r for r in report.rows if r.license_number in added]
            first = save_snapshots(c, report, tables, now)
        for number in added:
            base = first[number]["id"] if first else None
            c.execute("""insert into watched_licenses (customer_id, license_number, added_at,
                         license_baseline, insurance_baseline, bond_baseline) values (%s, %s, %s, %s, %s, %s)""",
                      (customer_id, number, now, base, base, base))
    return added, missing, over


def remove(c, customer_id, watched_id, now):
    c.execute("update watched_licenses set removed_at = %s where id = %s and customer_id = %s and removed_at is null",
              (now, watched_id, customer_id))
    c.execute("""update alerts set status = 'dropped' where watched_id = %s and customer_id = %s
                 and status in ('pending', 'confirmed')""", (watched_id, customer_id))


# --- finding changes -----------------------------------------------------------

def on_hold(c):
    return c.execute("select 1 from job_runs where status = 'held' and released_at is null").fetchone() is not None


def _confirms(first, taken_at, versions):
    """The state reloads three times a day, so an hour alone could re-read the same copy."""
    return (taken_at - first["taken_at"] >= CONFIRM_AFTER
            and all(versions[p] > first["versions"][p] for p in changes.PARTS))


def evaluate(c, watches, current, now, confirm):
    """Compare each watched license with its baseline.

    Returns (licenses with a new change, records that are there but make no sense to us).
    """
    ids = {w[f"{p}_baseline"] for w in watches for p in changes.PARTS} - {None}
    pending = {(a["watched_id"], a["part"]): a for a in c.execute(
        "select * from alerts where status = 'pending' and watched_id = any(%s)", ([w["id"] for w in watches],))}
    known = snapshots(c, ids | {a["first_snapshot_id"] for a in pending.values()})
    new, unreadable = set(), set()
    for w in watches:
        snap = current.get(w["license_number"])
        if snap is None:
            continue
        found = snap["statuses"]
        for part in changes.PARTS:
            base, waiting = known.get(w[f"{part}_baseline"]), pending.get((w["id"], part))
            if base is None:
                change, settled = None, True
            elif part == "license":
                insurance = known.get(w["insurance_baseline"])
                change, settled = changes.compare_license(
                    base["statuses"][part], found[part], insurance and insurance["statuses"]["insurance"])
            else:
                fate = status.lost_cover(base["statuses"][part], base["records"][part], _day(base),
                                         snap["records"][part], _day(snap), NOUNS[part])
                change, settled = changes.compare_cover(
                    base["statuses"][part], found[part], fate, status.in_force(found["license"]), NOUNS[part])
            if change is None:
                license_ended = part != "license" and found["license"].state not in (
                    status.ACTIVE, status.EXPIRING, status.DATA_UNAVAILABLE)
                if waiting and (settled or license_ended):   # the license alert covers it
                    c.execute("update alerts set status = 'dropped' where id = %s", (waiting["id"],))
                if settled:
                    _set_baseline(c, w, part, snap)
                elif not license_ended:
                    unreadable.add(f"{w['license_number']} {part}: {found[part].detail or found[part].state}")
                continue
            key = f"{w['id']}:{part}:{base['id']}:{change.kind}"
            if part == "license":
                key += f":{found[part].label or found[part].state}"
            if waiting and waiting["dedupe_key"] == key:
                if confirm and _confirms(known[waiting["first_snapshot_id"]], snap["taken_at"], snap["versions"]):
                    c.execute("""update alerts set status = 'confirmed', message = %s, confirm_snapshot_id = %s
                                 where id = %s""", (change.message, snap["id"], waiting["id"]))
                    _set_baseline(c, w, part, snap)
                continue
            if waiting:
                c.execute("update alerts set status = 'dropped' where id = %s", (waiting["id"],))
            c.execute("""insert into alerts (customer_id, watched_id, license_number, part, kind, dedupe_key, status,
                                             message, baseline_snapshot_id, first_snapshot_id, created_at)
                         values (%s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                         on conflict (dedupe_key) do update set status = 'pending', message = excluded.message,
                             first_snapshot_id = excluded.first_snapshot_id, created_at = excluded.created_at
                             where alerts.status = 'dropped'""",
                      (w["customer_id"], w["id"], w["license_number"], part, change.kind, key,
                       change.message, base["id"], snap["id"], now))
            new.add(w["license_number"])
    return new, unreadable


def _set_baseline(c, w, part, snap):
    c.execute(f"update watched_licenses set {part}_baseline = %s where id = %s", (snap["id"], w["id"]))   # part is ours


def remind(c, watches, current, now):
    """30, 14 and 3 days before a date. The key holds the date, so a renewal starts afresh."""
    today = now.astimezone(feed.PACIFIC).date()
    for w in watches:
        snap = current[w["license_number"]]
        if not status.in_force(snap["statuses"]["license"]):
            continue
        for part in changes.PARTS:
            found = snap["statuses"][part]
            if days := changes.reminder_days(found, today):
                c.execute("""insert into alerts (customer_id, watched_id, license_number, part, kind, dedupe_key,
                                                 status, message, until, first_snapshot_id, created_at)
                             values (%s, %s, %s, %s, 'reminder', %s, 'confirmed', %s, %s, %s, %s)
                             on conflict (dedupe_key) do nothing""",
                          (w["customer_id"], w["id"], w["license_number"], part,
                           f"{w['id']}:{part}:until:{found.until}:{days}",
                           changes.reminder_message(part, found), found.until, snap["id"], now))


def _watches_of(c, current):
    """Locked until we commit, so a sub cannot be removed, or a plan end, halfway through.
    Customers are locked first everywhere, so two transactions never wait for each other."""
    c.execute("select 1 from customers where subscription_status = any(%s) order by id for share", (list(MONITORED),))
    c.execute("select 1 from watched_licenses where removed_at is null order by id for update")
    return [w for w in monitored_watches(c) if w["license_number"] in current]


def monitored_watches(c):
    return c.execute("""select w.* from watched_licenses w join customers u on u.id = w.customer_id
                        where w.removed_at is null and u.subscription_status = any(%s) order by w.id""",
                     (list(MONITORED),)).fetchall()


# --- the two kinds of check --------------------------------------------------------

def daily_check(connect, now):
    """Check every watched license once a day. Returns 'ok', 'held', 'failed' or 'already done'."""
    today = now.astimezone(feed.PACIFIC).date()
    with connect() as c:
        if c.execute("select 1 from job_runs where job = 'daily' and run_date = %s and status <> 'failed'",
                     (today,)).fetchone():
            return "already done"
        watches = monitored_watches(c)
        last = _last_totals(c)
    numbers = sorted({w["license_number"] for w in watches})
    totals = None
    if numbers:
        try:
            report, tables = read_state(numbers, now)
            try:
                active = asyncio.run(feed.active_total())
            except Exception as error:
                raise CheckFailed(f"The statewide count could not be read. {type(error).__name__}: {error}") from error
            totals = {"active": active, **{p: t.count for p, t in zip(changes.PARTS, tables)}}
        except CheckFailed as error:
            return _failed(connect, now, "daily", str(error), len(numbers))
    with connect() as c:
        reasons, changed = [], set()
        if numbers:
            current = save_snapshots(c, report, tables, now)
            watches = _watches_of(c, current)
            changed, unreadable = evaluate(c, watches, current, now, confirm=False)
            remind(c, watches, current, now)
            share = len(changed) / len(numbers)
            if len(changed) >= HOLD_MINIMUM and share > HOLD_SHARE:
                reasons.append(f"{len(changed)} of {len(numbers)} watched licenses changed in one check ({share:.0%}).")
            reasons += _swings(totals, last)
            if not reasons and not on_hold(c):      # suspect data must not confirm yesterday's changes
                evaluate(c, _watches_of(c, current), current, now, confirm=True)
            if unreadable:
                listed = "\n".join(sorted(unreadable))
                outbox.tell_owner(c, f"unreadable:{hashlib.sha256(listed.encode()).hexdigest()}",
                                  "Some state records could not be read",
                                  "These show as 'data unavailable' and cause no alerts. If the state has changed its "
                                  "format or added a new status, the code needs an update.", listed[:3000])
        outcome = "held" if reasons else "ok"
        run = _record(c, today, now, outcome, " ".join(reasons), len(numbers), len(changed), totals)
        if reasons:
            outbox.tell_owner(c, f"held:{run}", "All alerts are on hold", *reasons,
                              "This many changes at once is more likely bad data than real events. Compare a few with "
                              "L&I's lookup. Nothing is sent to customers until you run: python -m app.jobs release")
    return outcome


def _failed(connect, now, job, reason, count):
    today = now.astimezone(feed.PACIFIC).date()
    with connect() as c:
        _record(c, today, now, "failed", reason, count, job=job)
        outbox.tell_owner(c, f"feed:{today}", "Alerts are paused: the state's data has a problem",
                          reason, "Customers see a notice on their page. The check is retried every hour, "
                          "and alerts resume by themselves when the data is good again.")
    return "failed"


def _last_totals(c):
    """The last good run, and any later one the owner released. A level is fine if it fits either:
    a released level may be the new normal, or a glitch the state has since fixed."""
    rows = c.execute("""select distinct on (status) totals from job_runs where job = 'daily' and totals is not null
                        and (status = 'ok' or released_at is not null) order by status desc, id desc""").fetchall()
    return [r["totals"] for r in rows]


def _swings(totals, known):
    reasons = []
    for name, count in totals.items():
        levels = [k[name] for k in known if k.get(name)]
        if levels and all(abs(count - level) / level > TOTALS_SWING for level in levels):
            reasons.append(f"The statewide count of {name} records went from {levels[0]:,} to {count:,}.")
    return reasons


def _record(c, today, now, outcome, detail, checked, changed=0, totals=None, job="daily"):
    return c.execute("""insert into job_runs (job, run_date, started_at, status, detail, licenses_checked,
                                              licenses_changed, totals)
                        values (%s, %s, %s, %s, %s, %s, %s, %s) returning id""",
                     (job, today, now, outcome, detail, checked, changed, json.dumps(totals) if totals else None)
                     ).fetchone()["id"]


def confirm_changes(connect, now):
    """Look again at licenses with an unconfirmed change, once newer data can settle it."""
    with connect() as c:
        if on_hold(c):
            return "on hold"
        waiting = c.execute("""select s.license_number, s.taken_at, s.versions from alerts a
                               join snapshots s on s.id = a.first_snapshot_id
                               join customers u on u.id = a.customer_id
                               where a.status = 'pending' and s.taken_at <= %s and u.subscription_status = any(%s)""",
                            (now - CONFIRM_AFTER, list(MONITORED))).fetchall()
        last = _last_totals(c)
    if not waiting:
        return "nothing to confirm"
    numbers = sorted({w["license_number"] for w in waiting})
    try:
        report, tables = read_state(numbers, now)
        if swings := _swings({p: t.count for p, t in zip(changes.PARTS, tables)}, last):
            raise CheckFailed(" ".join(swings))
    except CheckFailed as error:
        return _failed(connect, now, "confirm", str(error), len(numbers))
    with connect() as c:
        if newest_run(c)["status"] == "failed":     # good again: take the notice down
            _record(c, now.astimezone(feed.PACIFIC).date(), now, "ok", "", len(numbers), job="confirm")
    versions = _versions(tables)
    ready = {w["license_number"] for w in waiting if _confirms(w, now, versions)}
    if not ready:
        return "no newer data yet"
    report.rows = [r for r in report.rows if r.license_number in ready]
    with connect() as c:
        current = save_snapshots(c, report, tables, now)
        evaluate(c, _watches_of(c, current), current, now, confirm=True)
    return "ok"


def newest_run(c):
    return c.execute("select * from job_runs order by id desc limit 1").fetchone()


def release(c, now):
    return c.execute("update job_runs set released_at = %s where status = 'held' and released_at is null returning id",
                     (now,)).fetchall()
