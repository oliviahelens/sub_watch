"""Real records come from tests/fixtures. Rows built here are synthetic edge cases."""
from datetime import date, timedelta

import pytest

from app import feed, status as s
from tests.conftest import records

TODAY = date(2026, 12, 26)
ACTIVE_LICENSE = {"contractorlicensestatus": "ACTIVE", "contractorlicensetypecode": "CC",
                  "licenseexpirationdate": "2028-01-01T00:00:00.000"}


def judge(number):
    license_ = (records(feed.GENERAL, number) or [None])[0]
    return (s.license_status(license_, TODAY),
            s.insurance_status(license_, records(feed.INSURANCE, number), TODAY),
            s.bond_status(license_, records(feed.BOND, number), TODAY))


def policy(end="2027-06-01", cancel=None, start="2026-06-01"):
    row = {"effectivedate": start, "expirationdate": end, "canceldate": cancel}
    return {k: v for k, v in row.items() if v is not None}   # the API leaves blanks out


def insurance(*rows):
    return s.insurance_status(ACTIVE_LICENSE, list(rows), TODAY)


def bond(expires=None, cancel=None, start="2024-01-01"):
    row = {"bondeffectivedate": start, "bondexpirationdate": expires, "bondcanceldate": cancel}
    return s.bond_status(ACTIVE_LICENSE, [{k: v for k, v in row.items() if v is not None}], TODAY)


@pytest.mark.parametrize("number, expected", [
    ("HANDYCS747LQ", (s.ACTIVE, s.ACTIVE, s.ACTIVE)),                          # two policies
    ("KENNEEL752BS", (s.ACTIVE, s.DATA_UNAVAILABLE, s.ACTIVE)),                # electrical
    ("CHPCO**055MC", (s.ACTIVE, s.DATA_UNAVAILABLE, s.ACTIVE)),                # savings, not insurance
    ("JJCONP*099PA", (s.ACTIVE, s.ACTIVE, s.DATA_UNAVAILABLE)),                # savings, not a bond
    ("ACEWOWI789M6", (s.ACTIVE, s.ACTIVE, s.DATA_UNAVAILABLE)),                # only an old bond listed
    ("RICHOHL821DT", (s.ACTIVE, s.EXPIRING, s.ACTIVE)),                        # cancels before it expires
    ("4DELEEL841OM", (s.ACTIVE, s.DATA_UNAVAILABLE, s.EXPIRING)),              # bond has a cancel date
    ("NEATPPL817KA", (s.SUSPENDED, s.DATA_UNAVAILABLE, s.DATA_UNAVAILABLE)),
    ("1PROPPP783NT", (s.LAPSED, s.DATA_UNAVAILABLE, s.DATA_UNAVAILABLE)),
    ("JUANHH*839MG", (s.OTHER, s.DATA_UNAVAILABLE, s.DATA_UNAVAILABLE)),       # re-licensed
    ("ZZZZZZZ000ZZ", (s.NOT_FOUND, s.DATA_UNAVAILABLE, s.DATA_UNAVAILABLE)),
])
def test_real_records(number, expected):
    assert tuple(x.state for x in judge(number)) == expected


def test_cancel_date_beats_expiry_date_on_a_real_record():
    assert judge("RICHOHL821DT")[1].until == date(2026, 12, 31)


def test_expiring_insurance_says_a_renewal_may_be_on_file():
    assert "renewal may already be filed" in judge("RICHOHL821DT")[1].detail


@pytest.mark.parametrize("days, state", [(0, s.LAPSED), (1, s.EXPIRING), (30, s.EXPIRING), (31, s.ACTIVE)])
def test_insurance_date_boundaries(days, state):
    assert insurance(policy(end=(TODAY + timedelta(days)).isoformat())).state == state


@pytest.mark.parametrize("days, state", [
    (-1, s.DATA_UNAVAILABLE), (0, s.EXPIRING), (30, s.EXPIRING), (31, s.ACTIVE)])
def test_license_date_boundaries(days, state):
    row = {**ACTIVE_LICENSE, "licenseexpirationdate": (TODAY + timedelta(days)).isoformat()}
    assert s.license_status(row, TODAY).state == state


@pytest.mark.parametrize("days_ago, state", [(1, s.LAPSED), (7, s.LAPSED), (8, s.DATA_UNAVAILABLE)])
def test_old_lapse_on_an_active_license_is_not_called_a_lapse(days_ago, state):
    assert bond(cancel=(TODAY - timedelta(days_ago)).isoformat()).state == state


def test_best_of_several_policies_wins():
    result = insurance(policy(end="2026-12-30"), policy(end="2027-09-01"), policy(cancel="2026-12-20"))
    assert (result.state, result.until) == (s.ACTIVE, date(2027, 9, 1))


@pytest.mark.parametrize("row", [
    policy(end=None), policy(end="garbage"), policy(end="5023-09-23"), policy(cancel="garbage"),
    policy(start="2027-01-05")])
def test_unusable_policy_dates_are_neither_a_lapse_nor_fine(row):
    assert insurance(row).state == s.DATA_UNAVAILABLE


def test_an_unreadable_policy_stops_us_calling_a_lapse():
    assert insurance(policy(cancel="2026-12-20"), policy(end="5023-09-23")).state == s.DATA_UNAVAILABLE


@pytest.mark.parametrize("kwargs, state", [
    ({"expires": "Until Canceled"}, s.ACTIVE), ({"expires": "01/10/2027"}, s.EXPIRING),
    ({"expires": "08/01/2224"}, s.DATA_UNAVAILABLE), ({"expires": "12/26/2026"}, s.LAPSED),
    ({}, s.DATA_UNAVAILABLE), ({"expires": "New wording"}, s.DATA_UNAVAILABLE)])
def test_bond_dates(kwargs, state):
    assert bond(**kwargs).state == state


def test_a_license_status_we_have_never_seen_is_not_guessed():
    assert s.license_status({**ACTIVE_LICENSE, "contractorlicensestatus": "PENDING"}, TODAY).state == s.DATA_UNAVAILABLE


def test_no_wording_calls_a_contractor_uninsured():
    for number in {r[feed.LIC] for r in records_all()}:
        assert not any("uninsured" in x.detail.lower() for x in judge(number))


def records_all():
    from tests.conftest import SAVED
    return SAVED[feed.GENERAL.id]["rows"]
