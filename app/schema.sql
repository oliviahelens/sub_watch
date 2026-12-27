-- Safe to run on every start.

-- Phase 1: how much the checker is used, and who asked about monitoring before it opened.
-- No IP addresses are stored, so this counts checks, not people.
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

create table if not exists customers (
    id bigint generated always as identity primary key,
    email text not null unique,
    created_at timestamptz not null default now(),
    stripe_customer_id text unique,
    stripe_subscription_id text,
    subscription_status text not null default 'none',   -- Stripe's word for it, or 'none'
    monitored_since timestamptz,                        -- when daily checks last (re)started
    trial_ends_at timestamptz,
    ends_at timestamptz                                 -- set when cancellation is scheduled
);
-- Only hashes of sign-in links and session cookies are kept.
create table if not exists signin_tokens (
    token_hash text primary key,
    email text not null,
    licenses text[] not null default '{}',
    expires_at timestamptz not null,
    used_at timestamptz
);
create table if not exists sessions (
    token_hash text primary key,
    customer_id bigint not null references customers,
    expires_at timestamptz not null
);

create table if not exists job_runs (
    id bigint generated always as identity primary key,
    job text not null check (job in ('daily', 'confirm')),
    run_date date not null,                             -- the day in Washington
    started_at timestamptz not null,
    status text not null check (status in ('ok', 'failed', 'held')),
    detail text not null default '',
    licenses_checked int not null default 0,
    licenses_changed int not null default 0,
    totals jsonb,                                       -- statewide counts, to spot bad data
    released_at timestamptz                             -- when the owner released a hold
);
create unique index if not exists one_daily_run on job_runs (run_date) where job = 'daily' and status <> 'failed';

-- What the state said about a license, and what we made of it. Never changed afterwards,
-- so any alert can be traced to the records behind it.
create table if not exists snapshots (
    id bigint generated always as identity primary key,
    license_number text not null,
    taken_at timestamptz not null,
    versions jsonb not null,                            -- when the state refreshed each dataset
    statuses jsonb not null,
    records jsonb not null
);
create index if not exists snapshots_by_license on snapshots (license_number, id desc);
create or replace function refuse_change() returns trigger language plpgsql as
    $$ begin raise exception 'snapshots are append-only'; end $$;
create or replace trigger snapshots_append_only before update or delete on snapshots
    for each row execute function refuse_change();
create or replace trigger snapshots_no_truncate before truncate on snapshots
    for each statement execute function refuse_change();

create table if not exists watched_licenses (
    id bigint generated always as identity primary key,
    customer_id bigint not null references customers,
    license_number text not null,
    added_at timestamptz not null,
    removed_at timestamptz,
    -- What this customer already knows. Alerts are differences from these.
    license_baseline bigint references snapshots,
    insurance_baseline bigint references snapshots,
    bond_baseline bigint references snapshots
);
create unique index if not exists watched_once on watched_licenses (customer_id, license_number)
    where removed_at is null;

create table if not exists emails (
    id bigint generated always as identity primary key,
    customer_id bigint references customers,            -- null for mail to the owner
    dedupe_key text not null unique,                    -- the same email can never be queued twice
    to_address text not null,
    subject text not null,
    body_text text not null,
    body_html text not null,
    created_at timestamptz not null default now(),
    status text not null default 'queued'
        check (status in ('queued', 'sending', 'sent', 'refused', 'unknown', 'withdrawn')),
    claimed_at timestamptz,
    sent_at timestamptz,
    error text not null default ''
);

create table if not exists alerts (
    id bigint generated always as identity primary key,
    customer_id bigint not null references customers,
    watched_id bigint not null references watched_licenses,
    license_number text not null,
    part text not null check (part in ('license', 'insurance', 'bond')),
    kind text not null check (kind in ('lapse', 'unlisted', 'restored', 'change', 'reminder')),
    dedupe_key text not null unique,
    status text not null check (status in ('pending', 'confirmed', 'emailed', 'dropped')),
    message text not null,
    until date,                                         -- reminders only: the end date they are about
    baseline_snapshot_id bigint references snapshots,   -- before
    first_snapshot_id bigint not null references snapshots,     -- first sign of the change
    confirm_snapshot_id bigint references snapshots,    -- the later check that agreed
    created_at timestamptz not null,
    email_id bigint references emails
);
create index if not exists open_alerts on alerts (status) where status in ('pending', 'confirmed');
