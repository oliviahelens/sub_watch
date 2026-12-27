"""Turn confirmed alerts and the week's checks into one email per customer."""
from collections import defaultdict
from datetime import datetime, time, timedelta

from . import feed, monitor, outbox, status

OVERDUE = timedelta(hours=27)   # a daily check that is this late has gone wrong
DAILY_HOUR = 9          # after the state's morning reload, which has finished by 8
WEEKLY_DEADLINE = 17    # by when we write even if the day's check has not worked


def name_of(snapshot, number):
    rows = snapshot["records"]["license"] if snapshot else []
    return (rows[0].get("businessname") if rows else None) or number


def link_of(snapshot, number):
    rows = snapshot["records"]["license"] if snapshot else []
    return feed.official_url(number, rows[0].get("ubi", "") if rows else "")


def send_alerts(c, now):
    """Queue one email per customer with everything confirmed. Nothing goes out during a hold."""
    if monitor.on_hold(c):
        return
    today = now.astimezone(feed.PACIFIC).date()
    alerts = c.execute("""select a.*, u.email, u.subscription_status from alerts a join customers u on u.id = a.customer_id
                          where a.status = 'confirmed' order by a.kind = 'reminder', a.id for update of a""").fetchall()
    newest_reminder = {(a["watched_id"], a["part"]): a["id"] for a in alerts if a["kind"] == "reminder"}
    current = monitor.latest(c, {a["license_number"] for a in alerts})
    first = monitor.snapshots(c, {a["first_snapshot_id"] for a in alerts})
    by_customer = defaultdict(list)
    for a in alerts:
        snap = current[a["license_number"]]
        outdated = a["kind"] == "reminder" and (
            a["until"] < today or snap["statuses"][a["part"]].until != a["until"]
            or newest_reminder[a["watched_id"], a["part"]] != a["id"])      # two can pile up during a hold
        if outdated or a["subscription_status"] not in monitor.MONITORED:
            c.execute("update alerts set status = 'dropped' where id = %s", (a["id"],))
            continue
        by_customer[a["customer_id"]].append({
            **a, "name": name_of(snap, a["license_number"]), "link": link_of(snap, a["license_number"]),
            "seen": first[a["first_snapshot_id"]]["taken_at"], "checked": snap["taken_at"]})
    for customer_id, items in by_customer.items():
        changed = {a["license_number"] for a in items if a["kind"] != "reminder"}
        ending = {a["license_number"] for a in items if a["kind"] == "reminder"} - changed
        subs = lambda n: f"{n} sub{'' if n == 1 else 's'}"
        subject = (f"State records changed for {subs(len(changed))}" if changed
                   else f"Dates coming up for {subs(len(ending))}")
        email_id = outbox.queue(c, f"alerts:{items[0]['id']}", items[0]["email"], subject, "alerts", customer_id,
                                changes=[a for a in items if a["kind"] != "reminder"],
                                reminders=[a for a in items if a["kind"] == "reminder"])
        c.execute("update alerts set status = 'emailed', email_id = %s where id = any(%s)",
                  (email_id, [a["id"] for a in items]))


GOOD_RUN = "job = 'daily' and (status = 'ok' or released_at is not null)"


def last_good_check(c):
    return c.execute(f"select max(started_at) as at from job_runs where {GOOD_RUN}").fetchone()["at"]


def send_weekly(c, now):
    """Every Monday, so silence never has to be trusted. Goes out late rather than not at all."""
    local = now.astimezone(feed.PACIFIC)
    monday = local.date() - timedelta(days=local.weekday())
    week_start = datetime.combine(monday, time(0), feed.PACIFIC)
    checked = last_good_check(c)
    fresh = checked is not None and checked.astimezone(feed.PACIFIC).date() == local.date() and not monitor.on_hold(c)
    overdue = local.hour >= WEEKLY_DEADLINE     # by then today's check has had its chance
    if not fresh and not overdue:
        return
    week = f"{monday:%G-W%V}"
    customers = c.execute("""select * from customers u where subscription_status = any(%s) and not exists
                             (select 1 from emails where dedupe_key = 'weekly:' || u.id || ':' || %s)
                             and monitored_since < %s""", (list(monitor.MONITORED), week, week_start)).fetchall()
    for customer in customers:
        watches = monitor.watched(c, customer["id"])
        if not watches or min(w["added_at"] for w in watches) >= week_start:
            continue
        waiting = {r["license_number"] for r in c.execute(
            "select license_number from alerts where customer_id = %s and status = 'pending'", (customer["id"],))}
        if waiting and not overdue:
            continue    # settle these first
        current = monitor.latest(c, [w["license_number"] for w in watches])
        groups = summarize(watches, current, waiting)
        subject = weekly_subject(groups, len(watches), fresh)
        outbox.queue(c, f"weekly:{customer['id']}:{week}", customer["email"], subject, "weekly", customer["id"],
                     groups=groups, total=len(watches), fresh=fresh, checked=checked,
                     **days_checked(c, customer["monitored_since"].astimezone(feed.PACIFIC), local))


def days_checked(c, since, local):
    """On how many of the last seven days, or of the days since they joined, the check worked."""
    first = max(since.date() + timedelta(days=since.hour >= DAILY_HOUR), local.date() - timedelta(days=6))
    good = c.execute(f"""select count(distinct run_date) as n from job_runs where {GOOD_RUN}
                         and licenses_checked > 0 and run_date between %s and %s""", (first, local.date())).fetchone()["n"]
    return {"good_days": good, "due_days": (local.date() - first).days + 1}


def rank(snapshot):
    """Which parts of a sub have a problem, a date coming up, or no data."""
    states = {part: s.state for part, s in snapshot["statuses"].items()} if snapshot else {}
    problems = [p for p, state in states.items()
                if state in (status.LAPSED, status.SUSPENDED, status.NOT_FOUND, status.OTHER)]
    soon = [p for p, state in states.items() if state == status.EXPIRING]
    gaps = [p for p, state in states.items() if state == status.DATA_UNAVAILABLE]
    return problems, soon, gaps


def summarize(watches, current, waiting):
    """Sort subs into look (a problem), soon, checking (unconfirmed), gaps (no data) and fine."""
    groups = {k: [] for k in ("look", "soon", "checking", "gaps", "fine")}
    for w in watches:
        number, snap = w["license_number"], current.get(w["license_number"])
        item = {"name": name_of(snap, number), "number": number, "link": link_of(snap, number), "notes": []}
        problems, soon, gaps = rank(snap)
        if number in waiting:
            groups["checking"].append(item)
            continue
        if snap is None:
            item["notes"].append("Not checked yet.")
        # The state hides cover for a license that is not active, so that gap is not news.
        for part in problems + soon + ([] if "license" in problems else gaps):
            s = snap["statuses"][part]
            when = f", {status.fmt(s.until)}" if s.until and part in soon else ""
            item["notes"].append(f"{part.capitalize()}: {(s.label or s.state).lower()}{when}{f'. {s.detail}' if s.detail else ''}")
        groups["look" if problems else "soon" if soon else "gaps" if gaps or not snap else "fine"].append(item)
    return groups


def weekly_subject(groups, total, fresh):
    if not fresh:
        return "Weekly check: we could not get good state data today"
    subs = f"{total} sub{'' if total == 1 else 's'}"
    verb = lambda n, one, many: f"{n} of {subs} {one if n == 1 else many}"
    if groups["look"]:
        return f"Weekly check: {verb(len(groups['look']), 'needs', 'need')} a look"
    if groups["checking"]:
        return f"Weekly check: we are double-checking {len(groups['checking'])} of {subs}"
    if groups["soon"]:
        return f"Weekly check: {verb(len(groups['soon']), 'has', 'have')} a date coming up"
    if groups["gaps"]:
        return f"Weekly check: state data is missing for {len(groups['gaps'])} of {subs}"
    return f"Weekly check: all clear for {subs}"
