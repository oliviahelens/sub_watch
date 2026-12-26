import email
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, feed, main
from app.licenses import parse_licenses
from app.ratelimit import RateLimit, client_key
from tests.conftest import NOW, FakeState


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_OUTBOX", str(tmp_path / "mail"))
    return tmp_path / "mail"


@pytest.fixture
def site(monkeypatch):
    real = feed.check

    async def fake(licenses):
        async with httpx.AsyncClient(transport=httpx.MockTransport(FakeState())) as client:
            return await real(licenses, client, NOW)
    monkeypatch.setattr(feed, "check", fake)
    monkeypatch.setattr(main, "check_limit", RateLimit((20, 3600)))
    monkeypatch.setattr(main, "email_limit", RateLimit((5, 3600)))
    monkeypatch.setattr(main, "recipient_limit", RateLimit((3, 86400)))
    main.reports.clear()
    return TestClient(main.app)


def run(site, text="HANDYCS747LQ"):
    page = site.post("/check", data={"licenses": text})
    return page, next(reversed(main.reports), None)


def test_parse_messy_paste():
    text = "Acme Construction\tcraFTHL981BZ\tSeattle\nlic# JJCONP*099PA, CRAFTHL981BZ\nCONSTRUCTION\nABCD*123"
    assert parse_licenses(text) == (["CRAFTHL981BZ", "JJCONP*099PA"], ["CONSTRUCTION", "ABCD*123"])


def test_a_typo_in_a_comma_list_is_reported():
    assert parse_licenses("CRAFTHL981BZ, JJCONP*099P")[1] == ["JJCONP*099P"]


def test_check_shows_statuses_disclaimer_and_official_link(site):
    page, _ = run(site, "HANDYCS747LQ\nNEATPPL817KA\nKENNEEL752BS\nJUANHH*839MG")
    assert page.status_code == 200
    for text in ("State records show", "not proof of coverage", "additional insured", "Suspended Dec 24, 2026",
                 "Not filed with L&amp;I", "Checked Dec 26, 2026, 11:30 AM Pacific", "LIC=NEATPPL817KA", ">Re-licensed<", "Expiration date Jul 7, 2021"):
        assert text in page.text


def test_limits_on_input(site):
    assert run(site, "hello")[0].status_code == 400
    many = "\n".join(f"ABCDEFG{n:03}AB" for n in range(26))
    page = run(site, many)[0]
    assert page.status_code == 400 and "26 license numbers" in page.text
    assert site.post("/check", data={"licenses": "A" * 70_000}).status_code == 413


def test_pasted_html_is_escaped(site):
    page, _ = run(site, "HANDYCS747LQ\n<script>alert(1)</script>")
    assert "<script" not in page.text.lower()


def test_check_is_rate_limited(site, monkeypatch):
    monkeypatch.setattr(main, "check_limit", RateLimit((2, 3600)))
    assert [run(site)[0].status_code for _ in range(3)] == [200, 200, 429]


def test_rate_limit_window_and_ipv6():
    now = [0]
    limit = RateLimit((1, 60), clock=lambda: now[0])
    assert limit.allow("a") and not limit.allow("a") and limit.allow("b")
    now[0] = 61
    assert limit.allow("a")
    assert client_key("2001:db8::1") == client_key("2001:db8::ffff") != client_key("2001:db8:1::1")


def test_email_report(site, outbox):
    _, key = run(site, "HANDYCS747LQ\nRICHOHL821DT")
    page = site.post("/email", data={"report_id": key, "email": "gc@example.com"})
    assert "Sent to gc@example.com" in page.text
    (sent,) = outbox.iterdir()
    message = email.message_from_bytes(sent.read_bytes(), policy=email.policy.default)
    assert message["To"] == "gc@example.com"
    for kind in ("plain", "html"):
        body = message.get_body((kind,)).get_content()
        assert "not proof of coverage" in body and "Dec 31, 2026" in body and "Expiring" in body


@pytest.mark.parametrize("address", ["nope", "a@b", "a@example.com\nBcc: b@example.com", "a@example.com,b@example.com"])
def test_bad_addresses_send_nothing(site, outbox, address):
    _, key = run(site)
    assert site.post("/email", data={"report_id": key, "email": address}).status_code == 400
    assert not outbox.exists()


def test_one_address_cannot_be_flooded(site, outbox):
    _, key = run(site)
    codes = [site.post("/email", data={"report_id": key, "email": "gc@example.com"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_unknown_report_is_refused(site, outbox):
    assert site.post("/email", data={"report_id": "x", "email": "gc@example.com"}).status_code == 410


def test_offers_are_hidden_until_set_up(site, monkeypatch):
    for name in ("MAIL_OUTBOX", "SMTP_HOST", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    page, key = run(site)
    assert "Email this report" not in page.text and "every day" not in page.text
    assert site.post("/interest", data={"report_id": key, "email": "gc@example.com"}).status_code == 410


def test_database_trouble_does_not_break_a_check(site, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    assert run(site)[0].status_code == 200


@pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="set TEST_DATABASE_URL to run")
def test_usage_and_interest_are_saved(site, monkeypatch):
    import psycopg
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    with psycopg.connect(url) as c:
        c.execute("drop table if exists checks, monitoring_interest")
    db.init()
    db.init()   # safe to run twice
    _, key = run(site)
    for _ in range(2):
        assert "when monitoring opens" in site.post(
            "/interest", data={"report_id": key, "email": "GC@example.com"}).text
    with psycopg.connect(url) as c:
        assert c.execute("select license_count from checks").fetchall() == [(1,)]
        assert c.execute("select email, license_count from monitoring_interest").fetchall() == [("gc@example.com", 1)]
