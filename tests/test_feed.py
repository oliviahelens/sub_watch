import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import feed, status as s
from tests.conftest import NOW, FakeState

GOOD = "HANDYCS747LQ"


def check(*licenses, change=lambda *a: None, now=NOW):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(FakeState(change))) as client:
            return await feed.check(list(licenses), client, now)
    return asyncio.run(run())


def states(row):
    return row.license.state, row.insurance.state, row.bond.state


def test_order_is_kept_and_records_match_on_number():
    report = check("ZZZZZZZ000ZZ", GOOD)
    assert [r.license_number for r in report.rows] == ["ZZZZZZZ000ZZ", GOOD]
    assert states(report.rows[1]) == (s.ACTIVE, s.ACTIVE, s.ACTIVE)
    assert report.notices == []


def down(code):
    return httpx.Response(code, json={"message": "error"})


@pytest.mark.parametrize("dataset, expected", [
    (feed.INSURANCE, (s.ACTIVE, s.DATA_UNAVAILABLE, s.ACTIVE)),
    (feed.BOND, (s.ACTIVE, s.ACTIVE, s.DATA_UNAVAILABLE)),
    (feed.GENERAL, (s.DATA_UNAVAILABLE,) * 3)])
@pytest.mark.parametrize("code", [400, 429, 503])   # 400 is what a renamed column causes
def test_a_dataset_that_is_down_is_never_a_lapse_or_a_pass(dataset, expected, code):
    report = check(GOOD, change=lambda d, *_: down(code) if d == dataset.id else None)
    assert states(report.rows[0]) == expected
    assert "unavailable" in report.notices[0]


def test_license_is_not_reported_missing_when_the_license_data_is_down():
    report = check("ZZZZZZZ000ZZ", change=lambda d, *_: down(503) if d == feed.GENERAL.id else None)
    assert report.rows[0].license.state == s.DATA_UNAVAILABLE


def test_one_failure_is_retried():
    report = check(GOOD, change=lambda d, is_count, attempt: down(503) if attempt == 1 else None)
    assert states(report.rows[0]) == (s.ACTIVE, s.ACTIVE, s.ACTIVE)


def test_a_half_loaded_table_is_not_trusted():
    def change(dataset, is_count, attempt):
        if dataset == feed.GENERAL.id:
            headers = {"last-modified": "Sat, 26 Dec 2026 15:36:00 GMT"}
            return httpx.Response(200, json=[{"n": "40000"}] if is_count else [], headers=headers)
    assert check(GOOD, change=change).rows[0].license.state == s.DATA_UNAVAILABLE


def test_a_reload_between_the_two_reads_is_not_trusted():
    def change(dataset, is_count, attempt):
        if dataset == feed.INSURANCE.id and is_count:
            return httpx.Response(200, json=[{"n": "77355"}],
                                  headers={"last-modified": "Sat, 26 Dec 2026 20:20:00 GMT"})
    assert check(GOOD, change=change).rows[0].insurance.state == s.DATA_UNAVAILABLE


def test_not_json_and_timeouts_are_handled():
    assert check(GOOD, change=lambda *_: httpx.Response(200, text="<html>")).rows[0].license.state == s.DATA_UNAVAILABLE

    def timeout(*_):
        raise httpx.ConnectTimeout("slow")
    assert check(GOOD, change=timeout).refreshed_at is None


def test_stale_data_gets_a_notice():
    assert check(GOOD, now=NOW + timedelta(hours=24)).notices == []
    assert "has not refreshed" in check(GOOD, now=NOW + timedelta(hours=48)).notices[0]


def test_the_day_changes_at_pacific_midnight():
    """This real policy ends Dec 27. At 06:00 UTC on the 27th it is still the 26th in Washington."""
    late_on_26th = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)
    assert check("AGFLOFL844OW", now=late_on_26th).rows[0].insurance.state == s.EXPIRING
    assert check("AGFLOFL844OW", now=late_on_26th + timedelta(hours=3)).rows[0].insurance.state == s.LAPSED


def test_official_link_escapes_stars():
    assert check("JJCONP*099PA").rows[0].official_url == (
        "https://secure.lni.wa.gov/verify/Detail.aspx?UBI=601344009&LIC=JJCONP%2A099PA&SAW=")
