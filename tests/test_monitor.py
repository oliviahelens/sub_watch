"""Alerts over time. Each test starts from real saved records and says how it alters them."""
from datetime import datetime, timedelta

import psycopg
import pytest

from app import db, feed, jobs, mailer, monitor, outbox, status
from tests.conftest import NOW

ENDS_27 = "AGFLOFL844OW"        # policy ends Dec 27, 2026
ENDS_31 = "RICHOHL821DT"        # policy is canceled from Dec 31, 2026
CUTTIE, FOXPL, HANDY = GOOD = ["CUTTIEF995KD", "FOXPLPHA644R", "HANDYCS747LQ"]     # license, policy and bond all in force
MORE = ["BRANDAC773DO", "DESERLL867D8", "KKYCOCL871OP", "DOVELL*795BG"]
D27, D28, D29 = (2026, 12, 27), (2026, 12, 28), (2026, 12, 29)


def at(day, hour, minute=5):
    return datetime(*day, hour, minute, tzinfo=feed.PACIFIC)


def alerts(world):
    return [m for m in world.mail() if m.startswith("State records changed")]


def reminders(world):
    return [m for m in world.mail() if m.startswith("Dates coming up")]


# --- lapses -----------------------------------------------------------------------

def test_a_lapse_is_confirmed_by_newer_data_then_sent_once(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)     # the state deletes a policy when it ends
    morning = at(D27, 7, 40)
    assert world.tick(at(D27, 9), morning)["daily check"] == "ok"
    assert world.tick(at(D27, 10), morning)["confirm changes"] == "no newer data yet"
    assert alerts(world) == []
    for hour in (13, 14, 15, 18):
        world.tick(at(D27, hour), at(D27, 12, 39))
    world.day(D28), world.day(D29)
    (sent,) = alerts(world)
    for text in ("changed for 1 sub\n", ENDS_27, "State records show the last policy listed ended Dec 27, 2026",
                 "First seen Dec 27, 2026, 9:05 AM Pacific", "Checked again Dec 27, 2026, 1:05 PM Pacific",
                 "This is not proof of coverage", "additional insured", "LIC=AGFLOFL844OW", "/account"):
        assert text in sent, text
    (alert,) = world.sql("select * from alerts where kind = 'lapse'")
    before, first, second = (world.sql("select * from snapshots where id = %s", alert[f"{x}_snapshot_id"])[0]
                             for x in ("baseline", "first", "confirm"))
    assert before["records"]["insurance"][0]["expirationdate"].startswith("2026-12-27")
    assert first["records"]["insurance"] == second["records"]["insurance"] == []
    assert second["taken_at"] - first["taken_at"] >= timedelta(hours=1)
    assert all(second["versions"][p] > first["versions"][p] for p in ("license", "insurance", "bond"))


def test_newer_data_alone_is_not_enough_within_the_hour(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.tick(at(D27, 12, 10), at(D27, 7, 40))
    world.tick(at(D27, 13, 9), at(D27, 12, 39))
    assert alerts(world) == []
    world.tick(at(D27, 13, 10), at(D27, 12, 39))
    assert len(alerts(world)) == 1


def test_one_stale_dataset_blocks_confirmation(world):
    """All three datasets must be newer, because the state reloads them one after another."""
    first = {"taken_at": NOW, "versions": {"license": "1", "insurance": "1", "bond": "1"}}
    later = NOW + timedelta(hours=5)
    assert monitor._confirms(first, later, {"license": "2", "insurance": "2", "bond": "2"})
    for part in ("license", "insurance", "bond"):
        assert not monitor._confirms(first, later, {"license": "2", "insurance": "2", "bond": "2", part: "1"})


def test_a_blip_is_never_sent_but_a_later_real_lapse_is(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.delete(feed.INSURANCE, FOXPL)
    world.tick(at(D27, 9))
    world.state.restore(feed.INSURANCE, FOXPL)
    world.day(D27, (13, 18)), world.day(D28)
    assert alerts(world) == []
    assert [a["status"] for a in world.sql("select status from alerts where part = 'insurance' and kind <> 'reminder'")] == ["dropped"]
    world.state.delete(feed.INSURANCE, FOXPL)
    world.day(D29)
    (sent,) = alerts(world)
    assert "no longer list the policy that was in force through Apr 1, 2027" in sent
    assert "savings may be pledged" in sent and "lapse" not in sent.lower()


def test_flapping_within_one_wait_restarts_the_clock(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.delete(feed.INSURANCE, FOXPL)
    world.tick(at(D27, 9), at(D27, 7, 40))
    world.state.restore(feed.INSURANCE, FOXPL)
    world.tick(at(D27, 13), at(D27, 12, 39))
    world.state.delete(feed.INSURANCE, FOXPL)
    world.tick(at(D28, 9), at(D28, 7, 40))
    assert alerts(world) == []
    world.tick(at(D28, 13), at(D28, 12, 39))
    assert len(alerts(world)) == 1


def test_a_renewal_filed_in_time_causes_no_alert(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.edit(feed.INSURANCE, ENDS_27, effectivedate="2026-12-27T00:00:00.000", expirationdate="2027-12-27T00:00:00.000")
    world.day(D27), world.day(D28)
    assert alerts(world) == []


def test_a_late_renewal_is_reported_as_restored(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27)
    world.state.restore(feed.INSURANCE, ENDS_27)
    world.state.edit(feed.INSURANCE, ENDS_27, effectivedate="2026-12-27T00:00:00.000", expirationdate="2027-12-27T00:00:00.000")
    world.day(D28)
    assert len(alerts(world)) == 2 and "now list a policy in force through Dec 27, 2027" in alerts(world)[1]


@pytest.mark.parametrize("dataset, number, left_behind", [
    (feed.INSURANCE, "BRANDAC773DO", "canceled in 2024"),
    (feed.INSURANCE, "DESERLL867D8", "blank expiry since 2013"),
    (feed.BOND, "CUTTIEF995KD", "expiry typed as 2224"),
])
def test_old_records_left_behind_do_not_hide_a_lapse(world, dataset, number, left_behind):
    """7% of active licenses with a policy, and 71% with a bond, list more than one record."""
    world.customer(numbers=[number, FOXPL, HANDY])
    rows = world.state.rows[dataset.id]
    current = max((r for r in rows if r[feed.LIC] == number), key=lambda r: r.get("effectivedate") or r.get("bondeffectivedate"))
    rows.remove(current)
    assert any(r[feed.LIC] == number for r in rows)
    world.day(D27), world.day(D28)
    (sent,) = alerts(world)
    assert number in sent and "no longer list the" in sent


def test_old_records_do_not_hide_a_lapse_on_the_end_date(world):
    world.customer(numbers=["BRANDAC773DO", FOXPL, HANDY])
    current = next(r for r in world.state.rows[feed.INSURANCE.id] if r[feed.LIC] == "BRANDAC773DO" and not r.get("canceldate"))
    current["expirationdate"] = "2026-12-28T00:00:00.000"
    world.day(D27)
    world.state.rows[feed.INSURANCE.id].remove(current)
    world.day(D28), world.day(D29)
    (sent,) = alerts(world)
    assert "the last policy listed ended Dec 28, 2026, and no current policy" in sent


@pytest.mark.parametrize("canceled", ["2026-12-22", "2026-12-10"])     # within a week, and longer ago
def test_a_backdated_cancellation(world, canceled):
    world.customer(numbers=[FOXPL, *GOOD[:1], HANDY])
    world.state.edit(feed.BOND, FOXPL, bondexpirationdate=None, bondcanceldate=f"{canceled}T00:00:00.000")
    world.day(D27), world.day(D28)
    (sent,) = alerts(world)
    assert f"the last bond listed ended Dec {int(canceled[-2:])}, 2026, and no current bond" in sent


def test_a_lapse_held_for_longer_than_a_week_still_goes_out(world):
    world.customer(numbers=[*GOOD, *MORE[:3]])
    for number in GOOD:
        world.state.edit(feed.BOND, number, bondexpirationdate=None, bondcanceldate="2026-12-27T00:00:00.000")
    for day in range(27, 32):
        world.day((2026, 12, day), (9,))
    for day in range(1, 8):
        world.day((2027, 1, day), (9,))
    with db.connect() as c:
        monitor.release(c, at((2027, 1, 7), 10))
    world.day((2027, 1, 8))
    (sent,) = alerts(world)
    assert "changed for 3 subs" in sent and world.sql("select 1 from alerts where status = 'pending'") == []


def test_a_mistyped_start_date_is_not_a_gap_in_cover(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.edit(feed.INSURANCE, FOXPL, effectivedate="2206-04-01T00:00:00.000", expirationdate="2027-04-01T00:00:00.000")
    world.day(D27), world.day(D28)
    assert alerts(world) == [] and any("could not be read" in m for m in world.owner_mail())


def test_an_old_snapshot_does_not_show_a_lapse(world):
    world.customer("a@example.com", numbers=[FOXPL], status="canceled")     # policy to Apr 1, last looked at in December
    world.state.delete(feed.INSURANCE, FOXPL)
    world.state.reload(datetime(2027, 7, 1, 8, tzinfo=feed.PACIFIC))
    world.customer("b@example.com", numbers=[FOXPL], at=datetime(2027, 7, 1, 12, tzinfo=feed.PACIFIC))
    (snap,) = world.sql("select statuses from snapshots order by id desc limit 1")
    assert snap["statuses"]["insurance"]["state"] == status.DATA_UNAVAILABLE
    assert "ended Apr 1, 2027, but the license is still active" in snap["statuses"]["insurance"]["detail"]


def test_a_gap_before_a_future_policy_is_reported(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.edit(feed.INSURANCE, ENDS_27, effectivedate="2027-01-05T00:00:00.000", expirationdate="2028-01-05T00:00:00.000")
    world.day(D27)
    (sent,) = alerts(world)
    assert "list no policy in force. The policy on file does not start until Jan 5, 2027" in sent


def test_an_inferred_lapse_is_not_claimed_forever(world):
    """Still active a week later means something else is in place, usually pledged savings."""
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    for day in range(27, 32):
        world.day((2026, 12, day), (9,))
    for day in range(1, 6):
        world.day((2027, 1, day), (9, 13))
    (snap,) = world.sql("select statuses from snapshots where license_number = %s order by id desc limit 1", ENDS_27)
    assert snap["statuses"]["insurance"]["state"] == status.DATA_UNAVAILABLE
    assert len(alerts(world)) == 1      # and no second email about it


# --- licenses ---------------------------------------------------------------------------

def suspend(world, number, day="2026-12-28"):
    world.state.edit(feed.GENERAL, number, contractorlicensestatus="SUSPENDED", contractorlicensesuspenddate=f"{day}T00:00:00.000")
    world.state.delete(feed.INSURANCE, number)
    world.state.delete(feed.BOND, number)


def test_suspension_is_one_alert_about_the_license(world):
    world.customer(numbers=[FOXPL, *MORE])
    suspend(world, FOXPL)
    world.day(D28), world.day(D29)
    (sent,) = alerts(world)
    assert "this license was suspended Dec 28, 2026. It was active before." in sent
    assert sent.count("Official record") == 1       # nothing extra about the hidden policy and bond
    world.state.restore(feed.GENERAL, FOXPL), world.state.restore(feed.INSURANCE, FOXPL), world.state.restore(feed.BOND, FOXPL)
    world.day((2026, 12, 30))
    assert len(alerts(world)) == 2 and "as active. It was suspended before." in alerts(world)[1]


def test_lapse_followed_by_suspension(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27)
    suspend(world, ENDS_27)
    world.day(D28)
    assert len(alerts(world)) == 2 and "suspended Dec 28, 2026" in alerts(world)[1]


def test_suspension_before_the_lapse_is_confirmed(world):
    """The lapse is dropped as unconfirmable, and the suspension, which names the policy, replaces it."""
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.tick(at(D27, 9), at(D27, 7, 40))
    suspend(world, ENDS_27, "2026-12-27")
    world.tick(at(D27, 13), at(D27, 12, 39))
    assert alerts(world) == []
    world.tick(at(D27, 18), at(D27, 17, 20))
    (sent,) = alerts(world)
    assert "suspended Dec 27, 2026" in sent and "last insurance policy we saw listed ended Dec 27, 2026" in sent
    assert world.sql("select 1 from alerts where status = 'pending'") == []     # or it would be "checking" forever


def test_an_expired_license(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.edit(feed.GENERAL, FOXPL, contractorlicensestatus="EXPIRED", licenseexpirationdate="2026-12-27T00:00:00.000")
    world.state.delete(feed.INSURANCE, FOXPL), world.state.delete(feed.BOND, FOXPL)
    world.day(D28)
    (sent,) = alerts(world)
    assert "State records show this license expired Dec 27, 2026." in sent


def test_an_unknown_status_goes_to_the_owner_not_the_customer(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.edit(feed.GENERAL, FOXPL, contractorlicensestatus="ON FIRE")
    world.day(D27), world.day(D28)
    assert alerts(world) == []
    (told,) = [m for m in world.owner_mail() if "could not be read" in m]
    assert f"{FOXPL} license: The state lists a status we do not recognize" in told
    assert "all clear" not in world.mail()[-1].lower()


def test_unreadable_dates_go_to_the_owner_not_the_customer(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.edit(feed.INSURANCE, FOXPL, expirationdate=None)
    world.day(D27), world.day(D28)
    assert alerts(world) == [] and any("could not be read" in m for m in world.owner_mail())


# --- reminders -----------------------------------------------------------------------------

def test_reminders_at_30_14_and_3_days_each_once(world):
    start = datetime(2026, 11, 25, 9, 5, tzinfo=feed.PACIFIC)     # 36 days before Dec 31
    world.customer(numbers=[ENDS_31], at=start)
    sent_on, seen = [], 0
    for n in range(36):
        day = start + timedelta(days=n)
        for hours in (0, 1, 4):
            world.tick(day + timedelta(hours=hours))
        if len(reminders(world)) > seen:
            seen = len(reminders(world))
            sent_on.append((datetime(2026, 12, 31).date() - day.date()).days)
    assert sent_on == [30, 14, 3]
    assert "insurance policy ends Dec 31, 2026" in reminders(world)[0]
    assert "A renewal may already be filed" in reminders(world)[0]


def test_a_missed_day_still_reminds(world):
    world.customer(numbers=[ENDS_31], at=datetime(2026, 11, 25, 9, 5, tzinfo=feed.PACIFIC))
    world.tick(datetime(2026, 12, 4, 9, 5, tzinfo=feed.PACIFIC))   # 27 days left; the 30-day morning was missed
    assert len(reminders(world)) == 1


def test_a_renewal_stops_reminders_and_starts_new_ones(world):
    world.customer(numbers=[ENDS_31])
    world.day(D27)
    assert len(reminders(world)) == 1
    world.state.edit(feed.INSURANCE, ENDS_31, expirationdate="2027-12-31T00:00:00.000", canceldate=None)
    world.day(D28), world.day(D29)
    assert len(reminders(world)) == 1
    world.day((2027, 12, 1)), world.day((2027, 12, 17))     # 30 and 14 days before the new date
    assert len(reminders(world)) == 3 and "Dec 31, 2027" in reminders(world)[-1]


def test_reminder_buckets():
    today = NOW.date()
    until = lambda n: status.Status(status.ACTIVE, today + timedelta(days=n))
    from app.changes import reminder_days
    assert [reminder_days(until(n), today) for n in (31, 30, 15, 14, 4, 3, 0)] == [None, 30, 30, 14, 14, 3, 3]
    assert reminder_days(status.Status(status.ACTIVE, until_canceled=True), today) is None
    assert reminder_days(status.Status(status.LAPSED, today), today) is None


# --- time zones ------------------------------------------------------------------------------

def test_days_are_pacific_days(world):
    from datetime import timezone
    world.customer(numbers=[ENDS_27, *GOOD])
    late = datetime(2026, 12, 27, 7, 30, tzinfo=timezone.utc)     # still Dec 26, 11:30 PM in Washington
    world.tick(late)
    (run,) = world.sql("select run_date from job_runs")
    assert str(run["run_date"]) == "2026-12-26"
    (snap,) = world.sql("select statuses from snapshots where license_number = %s order by id desc limit 1", ENDS_27)
    assert snap["statuses"]["insurance"]["state"] == status.EXPIRING
    world.tick(datetime(2026, 12, 27, 16, 59, tzinfo=timezone.utc))     # 8:59 AM, before the daily hour
    assert len(world.sql("select 1 from job_runs")) == 1
    world.tick(datetime(2026, 12, 27, 17, 0, tzinfo=timezone.utc))
    assert len(world.sql("select 1 from job_runs")) == 2


def test_summer_time(world):
    world.customer(numbers=GOOD, at=datetime(2026, 7, 5, 12, tzinfo=feed.PACIFIC))
    from datetime import timezone
    assert "daily check" not in world.tick(datetime(2026, 7, 6, 15, 59, tzinfo=timezone.utc))
    assert world.tick(datetime(2026, 7, 6, 16, 0, tzinfo=timezone.utc))["daily check"] == "ok"      # 9 AM PDT


# --- running twice, at once, or crashing -------------------------------------------------------

def test_running_twice_changes_nothing(world):
    world.customer(numbers=[ENDS_27, ENDS_31, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D28, (9, 9, 9, 13, 13, 13, 18, 18))
    subjects = [m.split("\n")[0] for m in world.mail()]
    assert len(subjects) == len(set(subjects)) == 3     # the alert, the reminder and Monday's summary
    assert len(world.sql("select 1 from job_runs where status = 'ok'")) == 1


def test_two_runs_at_once(world):
    world.customer(numbers=GOOD)
    with db.connect() as other:
        other.execute("select pg_advisory_lock(%s)", (jobs.LOCK,))
        assert jobs.tick(at(D27, 9)) == ["another run is in progress"]
    assert world.tick(at(D27, 9))["daily check"] == "ok"


def test_a_crash_halfway_leaves_nothing_behind_and_is_retried(world, monkeypatch):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    before = len(world.sql("select 1 from snapshots"))
    with monkeypatch.context() as m:
        m.setattr(monitor, "remind", lambda *a: 1 / 0)
        assert any("daily check: ERROR" in line for line in jobs.tick(at(D27, 9)))
    assert len(world.sql("select 1 from snapshots")) == before and not world.sql("select 1 from job_runs")
    assert any("daily check step failed" in m for m in world.owner_mail())
    world.day(D27, (10, 13))
    assert len(alerts(world)) == 1


# --- bad data ------------------------------------------------------------------------------------

@pytest.mark.parametrize("trouble", ["down", "schema", "stale", "short"])
def test_bad_data_pauses_alerts_and_tells_the_owner_once(world, trouble):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    refreshed = None
    if trouble == "down":
        world.state.fail = 503
    elif trouble == "schema":
        world.state.fail = 400          # what the API answers when a column we ask for is gone
    elif trouble == "stale":
        refreshed = at((2026, 12, 25), 17)
    else:
        world.state.count[feed.INSURANCE.id] = 20_000
    for hour in (9, 10, 13):
        assert world.tick(at(D27, hour), refreshed)["daily check"] == "failed"
    assert world.mail() == []
    (told,) = world.owner_mail()
    assert "Alerts are paused" in told
    world.state.fail = None
    world.state.count[feed.INSURANCE.id] = 77_355
    world.tick(at(D27, 18), at(D27, 17, 20)), world.day(D28)
    assert len(alerts(world)) == 1


def test_trouble_while_confirming_keeps_the_change_waiting(world):
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.tick(at(D27, 9))
    world.state.fail = 503
    assert world.tick(at(D27, 13))["confirm changes"] == "failed"
    world.state.fail = None
    world.state.count[feed.INSURANCE.id] = 70_000       # a half-loaded copy, above the floor
    assert world.tick(at(D27, 14))["confirm changes"] == "failed"
    assert alerts(world) == []
    world.state.count[feed.INSURANCE.id] = 77_355
    world.tick(at(D27, 18))
    assert len(alerts(world)) == 1


def test_many_changes_hold_every_alert_until_the_owner_releases(world):
    world.customer(numbers=[ENDS_31, *GOOD, *MORE])
    for number in GOOD:
        world.state.delete(feed.INSURANCE, number)
    world.day(D27), world.day(D28), world.day(D29)
    assert not alerts(world) and not reminders(world)
    (told,) = [m for m in world.owner_mail() if "on hold" in m]
    assert "3 of 8 watched licenses changed in one check (38%)" in told
    assert "not an all-clear" in world.mail()[0]        # Monday's summary says so instead of staying quiet
    with db.connect() as c:
        assert len(monitor.release(c, at(D29, 19))) == 1
    world.day((2026, 12, 30))
    (sent,) = alerts(world)
    assert "changed for 3 subs" in sent and all(n in sent for n in GOOD)


def test_bad_data_that_fixes_itself_during_a_hold_is_never_sent(world):
    world.customer(numbers=[*GOOD, *MORE])
    for number in GOOD:
        world.state.delete(feed.INSURANCE, number)
    world.day(D27)
    for number in GOOD:
        world.state.restore(feed.INSURANCE, number)
    with db.connect() as c:
        monitor.release(c, at(D27, 19))
    world.day(D28), world.day(D29)
    assert alerts(world) == []


def test_suspect_data_does_not_confirm_an_earlier_change(world):
    world.customer(numbers=[ENDS_27, *GOOD, *MORE])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27, (9,))
    for number in GOOD:
        world.state.delete(feed.INSURANCE, number)
    world.day(D28, (9,))
    assert world.sql("select 1 from job_runs where status = 'held'")
    assert world.sql("select 1 from alerts where status = 'confirmed' and kind <> 'reminder'") == []
    for number in (ENDS_27, *GOOD):
        world.state.restore(feed.INSURANCE, number)
    world.state.edit(feed.INSURANCE, ENDS_27, effectivedate="2026-12-27T00:00:00.000", expirationdate="2027-12-27T00:00:00.000")
    with db.connect() as c:
        monitor.release(c, at(D28, 10))
    world.day(D28, (13, 18)), world.day(D29)
    assert alerts(world) == []


def test_a_reminder_held_until_after_a_renewal_is_not_sent(world):
    world.customer(numbers=[ENDS_31, *GOOD, *MORE])
    for number in GOOD:
        world.state.delete(feed.INSURANCE, number)
    world.day(D27)
    assert world.sql("select 1 from alerts where kind = 'reminder' and status = 'confirmed'")
    world.state.edit(feed.INSURANCE, ENDS_31, expirationdate="2027-12-31T00:00:00.000", canceldate=None)
    world.tick(at(D28, 9))
    with db.connect() as c:
        monitor.release(c, at(D28, 10))
    world.day(D28, (13,))
    assert len(alerts(world)) == 1 and ENDS_31 not in alerts(world)[0]


def test_releasing_after_the_state_fixes_a_count(world):
    world.customer(numbers=[ENDS_27, *GOOD, *MORE])
    world.day((2026, 12, 26), (13,))
    world.state.count[feed.INSURANCE.id] = 72_000
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27, (9,))
    world.state.count[feed.INSURANCE.id] = 77_355
    with db.connect() as c:
        assert len(monitor.release(c, at(D27, 12))) == 1
    world.day(D27, (13,))
    assert len(alerts(world)) == 1
    world.day(D28)
    assert world.sql("select 1 from job_runs where status = 'held' and run_date = '2026-12-28'") == []


def test_releasing_accepts_a_new_normal(world):
    world.customer(numbers=[*GOOD, *MORE])
    world.day((2026, 12, 26), (13,))
    world.state.count[feed.INSURANCE.id] = 72_000
    world.day(D27, (9,))
    with db.connect() as c:
        monitor.release(c, at(D27, 12))
    world.day(D28), world.day(D29)
    assert len(world.sql("select 1 from job_runs where status = 'held'")) == 1


def test_reminders_that_pile_up_in_a_hold_are_merged(world):
    world.customer(numbers=[ENDS_31, *GOOD, *MORE])
    for number in GOOD:
        world.state.delete(feed.INSURANCE, number)
    world.day(D27), world.day(D28)      # the 14-day and the 3-day reminders both fall due
    with db.connect() as c:
        monitor.release(c, at(D28, 19))
    world.tick(at(D28, 20))
    assert len(reminders(world)) + len(alerts(world)) == 1
    assert (reminders(world) + alerts(world))[0].count(f"({ENDS_31})") == 1


def test_two_changes_among_a_few_subs_are_not_a_mass_change(world):
    world.customer(numbers=[*GOOD, *MORE])
    for number in GOOD[:2]:
        world.state.delete(feed.INSURANCE, number)
    world.day(D27)
    assert "changed for 2 subs" in alerts(world)[0]


def test_a_swing_in_statewide_counts_holds_alerts(world):
    world.customer(numbers=[ENDS_27, *GOOD, *MORE])
    world.day((2026, 12, 26), (13,))
    world.state.active = 60_000
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27)
    assert alerts(world) == []
    assert any("active records went from 68,466 to 60,000" in m for m in world.owner_mail())


# --- who gets what ---------------------------------------------------------------------------------

def test_customers_only_hear_about_their_own_subs(world):
    world.customer("a@example.com", numbers=[ENDS_27, HANDY])
    world.customer("b@example.com", numbers=[ENDS_27, FOXPL])
    world.customer("c@example.com", numbers=[CUTTIE])
    world.customer("off@example.com", status="canceled", numbers=[ENDS_27])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.day(D27)
    assert [len(world.mail(f"{x}@example.com")) for x in ("a", "b", "c", "off")] == [1, 1, 0, 0]


def test_a_removed_sub_is_dropped_even_when_a_change_is_waiting(world):
    me = world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    world.tick(at(D27, 9), at(D27, 7, 40))
    with db.connect() as c:
        (sub,) = [w for w in monitor.watched(c, me) if w["license_number"] == ENDS_27]
        monitor.remove(c, me, sub["id"], at(D27, 11))
    world.day(D27, (13, 18)), world.day(D29)
    assert alerts(world) == []


def test_removing_a_sub_in_the_middle_of_a_check(world, monkeypatch):
    import threading
    me = world.customer(numbers=[ENDS_27, *GOOD])
    world.state.delete(feed.INSURANCE, ENDS_27)
    (sub,) = world.sql("select id from watched_licenses where license_number = %s", ENDS_27)

    def click():
        with db.connect() as c:
            monitor.remove(c, me, sub["id"], at(D27, 9))
    clicks, real = [], monitor.remind

    def remind(*args):
        clicks.append(threading.Thread(target=click))
        clicks[0].start()
        clicks[0].join(0.3)
        assert clicks[0].is_alive()     # it waits for the check to finish
        real(*args)
    monkeypatch.setattr(monitor, "remind", remind)
    world.tick(at(D27, 9))
    clicks[0].join(5)
    assert [a["status"] for a in world.sql("select status from alerts where part = 'insurance' and kind = 'lapse'")] == ["dropped"]


def test_problems_that_existed_when_a_sub_was_added_are_not_news(world):
    world.customer(numbers=["NEATPPL817KA", *GOOD])     # already suspended
    world.day(D27)
    assert world.mail() == []


def test_adding(world):
    me = world.customer()
    add = lambda numbers: monitor.add(db.connect, me, numbers, NOW)
    assert add([FOXPL, "ZZZZZZZ999ZZ"]) == ([FOXPL], ["ZZZZZZZ999ZZ"], [])
    assert add([FOXPL]) == ([], [], [])
    world.sql("""insert into watched_licenses (customer_id, license_number, added_at)
                 select %s, 'FAKE' || n, now() from generate_series(1, 48) n""", me)
    assert add([HANDY, CUTTIE]) == ([HANDY], [], [CUTTIE])


def test_adding_while_the_feed_is_down_starts_from_the_next_good_check(world):
    world.state.fail = 503
    world.customer(numbers=[ENDS_27, *GOOD])
    world.state.fail = None
    world.day(D27)
    assert alerts(world) == []      # it was already gone when we first looked properly
    world.state.delete(feed.INSURANCE, FOXPL)
    world.day(D28)
    assert len(alerts(world)) == 1


# --- the weekly summary --------------------------------------------------------------------------------

def weekly(world):
    return [m for m in world.mail() if m.startswith("Weekly check")]


def test_weekly_all_clear_on_monday_only(world):
    world.customer(numbers=GOOD)
    for day in range(27, 32):
        world.day((2026, 12, day))
    (sent,) = weekly(world)
    assert sent.startswith("Weekly check: all clear for 3 subs")
    assert "worked on 2 of the last 2 days" in sent and "Dec 28, 2026, 9:05 AM Pacific" in sent
    assert "This is not proof of coverage" in sent


@pytest.mark.parametrize("numbers, subject", [
    ([*GOOD, "NEATPPL817KA"], "1 of 4 subs needs a look"),
    ([*GOOD, ENDS_31], "1 of 4 subs has a date coming up"),
    ([*GOOD, "ACORNSI883JP"], "state data is missing for 1 of 4 subs"),
])
def test_weekly_is_never_all_clear_when_it_is_not(world, numbers, subject):
    world.customer(numbers=numbers)
    world.day(D28)
    (sent,) = weekly(world)
    assert subject in sent.split("\n")[0] and "all clear" not in sent.lower()


def test_weekly_lists_every_note_for_a_sub(world):
    world.customer(numbers=["KENNEEL752BS", *GOOD])     # an electrician: no insurance on file
    world.state.edit(feed.GENERAL, "KENNEEL752BS", licenseexpirationdate="2027-01-10T00:00:00.000")
    world.day(D28)
    assert "License: expiring, Jan 10, 2027" in weekly(world)[0] and "Insurance: data unavailable" in weekly(world)[0]


def test_weekly_waits_for_changes_being_checked_but_not_past_five(world):
    world.customer(numbers=[FOXPL, *MORE])
    world.state.delete(feed.INSURANCE, FOXPL)
    world.tick(at(D28, 9), at(D28, 7, 40))
    assert weekly(world) == []
    world.tick(at(D28, 17), at(D28, 7, 40))      # the state never reloaded, so still unconfirmed
    (sent,) = weekly(world)
    assert "we are double-checking 1 of 5 subs" in sent


def test_weekly_does_not_call_a_vanished_policy_no_problem(world):
    world.customer(numbers=[FOXPL, *MORE[:2]])
    world.state.delete(feed.INSURANCE, FOXPL)
    world.day(D27), world.day(D28)
    assert len(alerts(world)) == 1
    assert "state data is missing for 1 of 3 subs" in weekly(world)[0] and "no problem" not in weekly(world)[0].lower()


def test_weekly_after_a_monday_outage_waits_for_a_real_check(world):
    world.customer(numbers=GOOD)
    world.day(D27)
    world.day(D29, (2,))
    assert weekly(world) == []
    world.day(D29, (9,))
    assert "all clear" in weekly(world)[0] and "worked on 2 of the last 3 days" in weekly(world)[0]


def test_weekly_says_so_when_the_state_is_down(world):
    world.customer(numbers=GOOD)
    world.day(D27)
    world.state.fail = 503
    world.day(D28, (9, 13, 16))
    assert weekly(world) == []
    world.day(D28, (17, 18))
    (sent,) = weekly(world)
    assert "could not get good state data today" in sent and "this is not an all-clear" in sent
    assert "last good check was Dec 27" in sent


def test_weekly_starts_with_the_first_full_week(world):
    world.customer(numbers=GOOD, at=at(D28, 11))
    world.day(D28, (13, 18)), world.day(D29)
    assert weekly(world) == []
    world.day((2027, 1, 4))
    assert len(weekly(world)) == 1


def test_weekly_waits_a_week_for_someone_who_subscribes_midweek(world):
    me = world.customer(numbers=GOOD, status="none")    # added subs on Saturday, started the trial on Tuesday
    world.sql("update customers set subscription_status = 'trialing', monitored_since = %s where id = %s", at(D29, 11), me)
    world.day(D29, (13,)), world.day((2026, 12, 30))
    assert weekly(world) == []
    world.day((2027, 1, 4))
    assert len(weekly(world)) == 1


# --- email trouble ----------------------------------------------------------------------------------------

def failing(error):
    def send(*args):
        raise error
    return send


def test_email_that_was_not_accepted_is_retried(world, monkeypatch):
    world.customer(numbers=[ENDS_31])
    with monkeypatch.context() as m:
        m.setattr(mailer, "send", failing(mailer.NotSent("could not connect")))
        world.day(D27, (9, 10))
    assert world.mail() == []
    world.day(D27, (13, 18))
    assert len(world.mail()) == 1


def test_email_that_may_have_gone_is_not_sent_again(world, monkeypatch):
    world.customer(numbers=[ENDS_31])
    with monkeypatch.context() as m:
        m.setattr(mailer, "send", failing(TimeoutError("dropped")))
        world.tick(at(D27, 9))
    world.day(D27, (10, 13, 18))
    assert world.mail() == []
    (stuck,) = world.sql("select id from emails where to_address = 'gc@example.com'")
    assert any(f"resend {stuck['id']}" in m for m in world.owner_mail())
    assert jobs.main(["resend", str(stuck["id"])]) == 0
    world.tick(at(D27, 19))
    assert len(world.mail()) == 1


def test_two_senders_at_once_send_each_email_once(world, monkeypatch):
    for n in range(3):
        with db.connect() as c:
            outbox.queue(c, f"k{n}", f"gc{n}@example.com", "s", "simple", paragraphs=[])
    sent = []

    def send(to, *rest):
        sent.append(to)
        if len(sent) == 1:
            outbox.flush(db.connect, NOW)       # another process starts while the first is mid-send
    monkeypatch.setattr(mailer, "send", send)
    outbox.flush(db.connect, NOW)
    assert sorted(sent) == ["gc0@example.com", "gc1@example.com", "gc2@example.com"]


def test_a_run_killed_while_sending_is_noticed(world):
    world.customer(numbers=[ENDS_31])
    world.sql("""insert into emails (dedupe_key, to_address, subject, body_text, body_html, status, claimed_at)
                 values ('x', 'gc@example.com', 's', 't', 'h', 'sending', now() - interval '1 hour')""")
    world.tick(at(D27, 9))
    assert any("may not have arrived" in m for m in world.owner_mail())


def test_a_refused_address_goes_to_the_owner(world, monkeypatch):
    world.customer(numbers=[ENDS_31])
    real = mailer.send
    monkeypatch.setattr(mailer, "send", lambda to, *rest: failing(mailer.Refused("550 no such user"))()
                        if to == "gc@example.com" else real(to, *rest))
    world.day(D27)
    assert world.sql("select status from emails where to_address = 'gc@example.com'") == [{"status": "refused"}]
    assert "an email did not arrive" in health(datetime.now(feed.PACIFIC))
    assert any("was refused" in m for m in world.owner_mail())


# --- records and health ------------------------------------------------------------------------------------

@pytest.mark.parametrize("statement", ["update snapshots set statuses = '{}'", "delete from snapshots",
                                       "truncate snapshots cascade"])
def test_snapshots_cannot_be_changed(world, statement):
    world.customer(numbers=GOOD)
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        world.sql(statement)


def health(when):
    with db.connect() as c:
        return jobs.health(c, when)


def test_health(world, monkeypatch):
    assert health(NOW) == []        # nobody to watch for
    world.customer(numbers=GOOD)
    assert health(NOW + timedelta(hours=26)) == []
    assert health(NOW + timedelta(hours=28)) == ["the daily check is overdue"]
    world.day(D27)
    assert health(at(D28, 11)) == [] and health(at(D28, 13)) == ["the daily check is overdue"]


def test_a_long_watch_list_is_split_into_several_requests(world):
    import asyncio
    numbers = [f"ABCDEFG{n:03}AB" for n in range(450)] + [HANDY]
    general, insurance, bond = asyncio.run(feed.fetch(numbers))
    assert list(general.rows) == [HANDY] and len(insurance.rows[HANDY]) == 2
