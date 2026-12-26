"""Postgres access. Plain SQL; tables are described in schema.sql."""
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def configured():
    return bool(os.environ.get("DATABASE_URL"))


def connect():
    """One transaction per `with` block: commits at the end, rolls back on an error."""
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5, row_factory=dict_row)


def init():
    with connect() as c:
        c.execute("select pg_advisory_xact_lock(7001)")   # two processes may start together
        c.execute((Path(__file__).parent / "schema.sql").read_text())


def record_check(license_count):
    with connect() as c:
        c.execute("insert into checks (license_count) values (%s)", (license_count,))


def record_interest(email, license_count):
    with connect() as c:
        c.execute("""insert into monitoring_interest (email, license_count) values (%s, %s)
                     on conflict (email) do update set license_count = excluded.license_count""",
                  (email.lower(), license_count))
