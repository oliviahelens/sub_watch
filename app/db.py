"""Two small tables: how much the checker is used, and who wants monitoring.

No IP addresses are stored, so this counts checks, not people.
"""
import os

import psycopg

SCHEMA = """
create table if not exists checks (
    id bigint generated always as identity primary key,
    checked_at timestamptz not null default now(),
    license_count int not null
);
create table if not exists monitoring_interest (
    email text primary key,
    license_count int not null,
    created_at timestamptz not null default now()
);
"""


def configured():
    return bool(os.environ.get("DATABASE_URL"))


def _run(sql, params=None):
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as connection:
        connection.execute(sql, params)


def init():
    _run(SCHEMA)


def record_check(license_count):
    _run("insert into checks (license_count) values (%s)", (license_count,))


def record_interest(email, license_count):
    _run("""insert into monitoring_interest (email, license_count) values (%s, %s)
            on conflict (email) do update set license_count = excluded.license_count""",
         (email.lower(), license_count))
