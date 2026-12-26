# Sub Watch (working name)

Paste Washington contractor license numbers and see what state records show for license,
insurance and bond. The check is free. Customers who pay get a daily check, an email when a
record changes, a weekly summary and a history they can download.

- [docs/data.md](docs/data.md): the state's data and its traps
- [docs/running.md](docs/running.md): going live, what the owner is told, and what to do about it
- [docs/support-replies.md](docs/support-replies.md): draft answers to common questions

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

```bash
MAIL_OUTBOX=out/mail .venv/bin/uvicorn app.main:app --reload
```

```bash
TEST_DATABASE_URL=postgresql://localhost/subwatch_test .venv/bin/python -m pytest
```

The tests **wipe** that database, so its name must contain "test". Without the variable, the
monitoring, sign-in and billing tests are skipped.

## Settings

| Variable | What it does |
|---|---|
| `DATABASE_URL` | Postgres. Without it, only the free check works |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM` | Email. Replies go to `MAIL_FROM`, so use a mailbox someone reads |
| `APP_URL` | The site's address, used in emailed links, such as `https://example.com` |
| `OWNER_EMAIL` | Where problems are reported |
| `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICE_ID` | Billing. A key that is not a test key is refused |
| `STRIPE_LIVE_APPROVED_BY_OWNER` | Set to `yes`, by the owner only, to allow a live key |
| `MAIL_OUTBOX` | Local work: writes emails to this folder instead of sending them |

Paid monitoring is offered only when all but the last two are set. Until then the site shows a
"tell me when it opens" form.

## How an alert happens

1. An hourly job runs. From 9 AM Pacific it checks every watched license, once a day, and saves
   what the state said in `snapshots`, which cannot be edited or deleted.
2. A difference from what the customer already knows becomes a **pending** alert.
3. At least an hour later, and only once the state has published newer data, it looks again. If
   both agree, the alert is **confirmed** and emailed. If not, it is **dropped**.
4. Reminders (30, 14 and 3 days before a date) go out without a second look.

Alerts stop, and the owner is told, if the data is missing, half-loaded, older than 36 hours or
in a new format. They are held for the owner if over 5% of watched licenses (and at least three)
change in one check, or if a statewide count moves by over 2%.

## Layout

- `app/status.py`: records into statuses. `app/changes.py`: what is worth telling a customer.
  Neither uses the network or a clock. Start here.
- `app/feed.py`: reads data.wa.gov. `app/monitor.py`: snapshots, changes, confirmation, holds.
- `app/notify.py`: alert and weekly emails. `app/outbox.py`: sends each email once.
- `app/jobs.py`: the hourly job and the owner's commands.
- `app/main.py`: the free checker. `app/account.py`: sign-in, watch list, history, billing pages.
- `app/billing.py`: Stripe. `app/auth.py`: sign-in links. `app/schema.sql`: tables.
- `scripts/`: Phase 0 measurements and test fixture capture.
