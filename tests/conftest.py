import copy
import json
import os
import pathlib
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app import db, feed, jobs, monitor

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
SAVED = {d.id: json.loads((FIXTURES / f"{name}.json").read_text())
         for name, d in (("general", feed.GENERAL), ("insurance", feed.INSURANCE), ("bond", feed.BOND))}
# The day the fixtures were captured.
NOW = datetime(2026, 12, 26, 11, 30, tzinfo=feed.PACIFIC)


def records(dataset, license_number):
    return [r for r in SAVED[dataset.id]["rows"] if r[feed.LIC] == license_number]


class FakeState:
    """Serves the saved responses. `change(dataset_id, is_count, attempt)` may replace one."""

    def __init__(self, change=lambda *a: None):
        self.change, self.calls = change, []

    def __call__(self, request):
        dataset = request.url.path.split("/")[-1].removesuffix(".json")
        saved, is_count = SAVED[dataset], "count" in request.url.params["$select"]
        attempt = self.calls.count((dataset, is_count)) + 1
        self.calls.append((dataset, is_count))
        if (changed := self.change(dataset, is_count, attempt)) is not None:
            return changed
        body = saved["count"] if is_count else [
            r for r in saved["rows"] if f"'{r[feed.LIC]}'" in request.url.params["$where"]]
        return httpx.Response(200, json=body, headers={"last-modified": saved["last_modified"]})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(feed, "RETRY_SECONDS", 0)


class State:
    """The state's API over time: the real saved responses, plus whatever a test changes."""

    def __init__(self):
        self.rows = {id_: copy.deepcopy(saved["rows"]) for id_, saved in SAVED.items()}
        self.count = {id_: int(saved["count"][0]["n"]) for id_, saved in SAVED.items()}
        self.active = 68_466
        self.fail = None        # a status code to answer everything with
        self.refreshed = NOW

    def reload(self, when):
        self.refreshed = when

    def edit(self, dataset, number, **fields):
        for row in self.rows[dataset.id]:
            if row[feed.LIC] == number:
                row.update(fields)

    def delete(self, dataset, number):
        self.rows[dataset.id] = [r for r in self.rows[dataset.id] if r[feed.LIC] != number]

    def restore(self, dataset, number):
        self.delete(dataset, number)
        self.rows[dataset.id] += copy.deepcopy(records(dataset, number))

    def __call__(self, request):
        if self.fail:
            return httpx.Response(self.fail, json={"message": "Query coordinator error"})
        id_, params = request.url.path.split("/")[-1].removesuffix(".json"), request.url.params
        if "count" in params["$select"]:
            body = [{"n": str(self.active if "$where" in params else self.count[id_])}]
        else:
            body = [r for r in self.rows[id_] if f"'{r[feed.LIC]}'" in params["$where"]]
        return httpx.Response(200, json=body, headers={"last-modified": format_datetime(
            self.refreshed.astimezone(timezone.utc), usegmt=True)})


class World:
    """A database, a state API and a mailbox to run days through."""

    def __init__(self, folder):
        self.state, self.folder = State(), folder

    def customer(self, email="gc@example.com", status="active", numbers=(), at=NOW):
        with db.connect() as c:
            id_ = c.execute("""insert into customers (email, subscription_status, monitored_since) values (%s, %s, %s)
                               returning id""", (email, status, at)).fetchone()["id"]
        if numbers:
            assert monitor.add(db.connect, id_, list(numbers), at)[0] == list(numbers)
        return id_

    def tick(self, when, refreshed=None):
        self.state.reload(refreshed or when - timedelta(minutes=25))
        lines = jobs.tick(when)
        assert not [line for line in lines if "ERROR" in line], lines
        return dict(line.split(": ", 1) for line in lines)

    def day(self, date, hours=(9, 10, 13, 18)):
        """A normal day: the state reloads at 7:40, 12:39 and 17:20, and cron runs hourly."""
        reloads = [datetime(*date, 17, 20, tzinfo=feed.PACIFIC) - timedelta(days=1)] + [datetime(*date, h, m, tzinfo=feed.PACIFIC) for h, m in ((7, 40), (12, 39), (17, 20))]
        for hour in hours:
            when = datetime(*date, hour, 5, tzinfo=feed.PACIFIC)
            self.tick(when, max(r for r in reloads if r < when))

    def mail(self, to="gc@example.com"):
        """Everything sent to an address so far, as 'subject + text body', oldest first."""
        with db.connect() as c:
            sent = c.execute("select * from emails where status = 'sent' and to_address = %s order by id", (to,)).fetchall()
        for m in sent:      # rules that hold for every email, whatever it is about
            assert "uninsured" not in (m["body_text"] + m["body_html"]).lower()
        return [f"{m['subject']}\n{m['body_text']}" for m in sent]

    def owner_mail(self):
        return self.mail("owner@example.com")

    def sql(self, query, *args):
        with db.connect() as c:
            done = c.execute(query, args)
            return done.fetchall() if done.description else None


@pytest.fixture
def world(monkeypatch, tmp_path):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to run")
    assert "test" in url.rsplit("/", 1)[-1], "this wipes the database, so its name must contain 'test'"
    for name, value in {"DATABASE_URL": url, "MAIL_OUTBOX": str(tmp_path / "mail"), "OWNER_EMAIL": "owner@example.com",
                        "APP_URL": "https://subwatch.example"}.items():
        monkeypatch.setenv(name, value)
    with db.connect() as c:
        c.execute("drop schema public cascade; create schema public")
    db.init()
    made = World(tmp_path / "mail")
    fetch, active_total = feed.fetch, feed.active_total

    async def through(work, *args, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(made.state)) as client:
            return await work(*args, client=client, **kwargs)
    monkeypatch.setattr(feed, "fetch", lambda numbers, errors=None: through(fetch, numbers, errors=errors))
    monkeypatch.setattr(feed, "active_total", lambda: through(active_total))
    return made
