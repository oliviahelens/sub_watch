"""Everything that runs on a schedule. Run hourly from cron:

    python -m app.jobs tick

It works out what is due, so running it twice, late or after an outage is safe. For the owner:

    python -m app.jobs status       what is going on
    python -m app.jobs release      send alerts that were held
    python -m app.jobs resend 123   send one email again
"""
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta

from . import db, feed, mailer, monitor, notify, outbox

log = logging.getLogger(__name__)
LOCK = 7002


def tick(now, connect=db.connect):
    """Run whatever is due. Returns a line per step."""
    guard = connect()   # holds the lock for the whole run, separate from the work itself
    try:
        if not guard.execute("select pg_try_advisory_lock(%s) as got", (LOCK,)).fetchone()["got"]:
            return ["another run is in progress"]
        guard.commit()
        done = []

        def step(name, work):
            try:
                done.append(f"{name}: {work() or 'ok'}")
            except Exception as error:
                log.exception("%s failed", name)
                done.append(f"{name}: ERROR {error}")
                with connect() as c:
                    outbox.tell_owner(c, f"crash:{name}:{now:%Y-%m-%d}", f"The {name} step failed",
                                      traceback.format_exc(limit=-3))

        def in_transaction(work):
            with connect() as c:
                return work(c, now)

        if now.astimezone(feed.PACIFIC).hour >= notify.DAILY_HOUR:
            step("daily check", lambda: monitor.daily_check(connect, now))
        step("confirm changes", lambda: monitor.confirm_changes(connect, now))
        step("alerts", lambda: in_transaction(notify.send_alerts))
        step("weekly summary", lambda: in_transaction(notify.send_weekly))
        step("tidy", lambda: in_transaction(tidy))
        step("email", lambda: outbox.flush(connect, now))
        return done
    finally:
        if not guard.closed and not guard.broken:   # closing alone frees the lock a moment later
            guard.execute("select pg_advisory_unlock(%s)", (LOCK,))
        guard.close()


def tidy(c, now):
    c.execute("delete from signin_tokens where expires_at < %s", (now - timedelta(days=1),))
    c.execute("delete from sessions where expires_at < %s", (now,))


def health(c, now):
    """Problems worth waking the owner for. An uptime monitor reads this through /healthz."""
    problems = []
    oldest = c.execute("""select min(greatest(w.added_at, u.monitored_since)) as at from watched_licenses w join customers u on u.id = w.customer_id
                          where w.removed_at is null and u.subscription_status = any(%s)""",
                       (list(monitor.MONITORED),)).fetchone()["at"]
    last = notify.last_good_check(c)
    if oldest and max(oldest, last or oldest) < now - notify.OVERDUE:
        problems.append("the daily check is overdue")
    if monitor.on_hold(c):
        problems.append("alerts are on hold")
    if c.execute("select 1 from emails where status = 'queued' and created_at < %s", (now - timedelta(hours=3),)).fetchone():
        problems.append("email is not going out")
    if c.execute("select 1 from emails where status in ('refused', 'unknown') and created_at > %s",
                 (now - timedelta(days=1),)).fetchone():
        problems.append("an email did not arrive")      # a notice about it may be stuck the same way
    return problems


def main(args):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    now = datetime.now(feed.PACIFIC)
    db.init()
    if args == ["tick"]:
        if not mailer.configured() or not os.environ.get("OWNER_EMAIL"):
            log.warning("email or OWNER_EMAIL is not set up, so nobody hears about problems")
        lines = tick(now)
        print("\n".join(lines))
        return any("ERROR" in line or line.endswith("failed") for line in lines)
    with db.connect() as c:
        if args == ["status"]:
            for run in c.execute("select * from job_runs order by id desc limit 7"):
                print(run["run_date"], run["status"], f"{run['licenses_checked']} checked,",
                      f"{run['licenses_changed']} changed", run["detail"])
            for mail in c.execute("""select * from emails where status in ('refused', 'unknown')
                                     or (status = 'queued' and error <> '') order by id desc limit 20"""):
                print("Email", mail["id"], mail["status"], mail["to_address"], mail["subject"], "|", mail["error"])
            print("Problems:", ", ".join(health(c, now)) or "none")
        elif args == ["release"]:
            print(f"Released {len(monitor.release(c, now))} hold(s). Alerts go out once newer state data agrees.")
        elif len(args) == 2 and args[0] == "resend" and args[1].isdigit():
            done = c.execute("""update emails set status = 'queued', error = '' where id = %s
                                and status in ('unknown', 'refused') returning id""", (args[1],)).fetchone()
            print("It will go out on the next run." if done else "No email with that number needs sending again.")
        else:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
