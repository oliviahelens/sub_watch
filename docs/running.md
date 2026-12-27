# Running Sub Watch

## Before it can go live

Only the owner can do these.

1. Get a host, a domain, a Postgres database with daily backups, and a transactional email account.
   Set up the domain records (SPF, DKIM, DMARC) that the email provider asks for, or alerts may land in spam.
2. In Stripe **test mode**, create a product with a $29 monthly price in US dollars. The site refuses to open
   Checkout if the price in Stripe differs from the price it shows (`PRICE` in `app/billing.py`).
3. In Stripe, add a webhook to `<APP_URL>/stripe/webhook` for these events:
   `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `customer.subscription.trial_will_end`, `invoice.payment_failed`.
4. In Stripe's customer portal settings, allow updating cards and canceling at the end of the billing period. Do not allow changing plans or quantities.
5. In Stripe's subscription settings, cancel a subscription after all payment retries fail. Turn off Stripe's own
   trial-ending and failed-payment emails, because Sub Watch sends those.
6. Set the variables in the [README](../README.md#settings), then sign up with a Stripe test card and go through
   trial, cancellation and a failed payment.
7. Ask L&I whether paid use of the three datasets is fine. The bond dataset states no license: see
   [data.md](data.md#terms-of-use).
8. Approve the terms of service, privacy policy and liability wording, ideally after a lawyer has read them. **They are
   not written yet, and the site links to none.** Automatic renewal has its own rules, so ask about that too.
9. Only then switch to a live Stripe key and set `STRIPE_LIVE_APPROVED_BY_OWNER=yes`.

## On the host

One web process, without access logs because sign-in links are in the address:

```bash
.venv/bin/uvicorn app.main:app --port 8000 --no-access-log --proxy-headers --forwarded-allow-ips 127.0.0.1
```

One cron entry. Hourly, because a change has to be checked again after the state's next reload. Running it late or
twice is harmless.

```
5 * * * * cd /srv/sub_watch && .venv/bin/python -m app.jobs tick >> tick.log 2>&1
```

Point a free uptime monitor at `<APP_URL>/healthz`. It answers 503, with the reason, when the daily check is overdue,
alerts are on hold, an email did not arrive or the database is down. This is the only thing that notices if the whole host or
the email account stops working.

## What the owner hears about

| Email | What to do |
|---|---|
| Alerts are paused: the state's data has a problem | Usually nothing. It retries hourly. If it lasts a day, see whether the dataset has changed on data.wa.gov |
| All alerts are on hold | Compare a few changed licenses with L&I's lookup. If they are real, run `release`. If not, wait for the state's next good copy and run `release`: changes that went away are dropped, never sent |
| Some state records could not be read | A new status or date format. The code needs an update |
| An email may not have arrived | Check the email provider's log. If it never went, run `resend` with its number |
| An email was refused | The mail server rejected the address. That customer is not getting alerts. Fix the address with them, then run `resend` |
| A customer could not reach the payment page | The message has Stripe's reason |
| A customer may be paying twice | Cancel and refund one in Stripe |
| The ... step failed | A bug. The step is retried every hour |

```bash
.venv/bin/python -m app.jobs status
```

```bash
.venv/bin/python -m app.jobs release
```

```bash
.venv/bin/python -m app.jobs resend 123
```

A hold can happen for real when few licenses are watched: three policies ending on the same day is over 5% of
anything under 60. January 1 is a likely one.

## Tracing an alert

Each row in `alerts` names the snapshots before the change, at the first sign of it, and at the second look. Each
snapshot holds the state's own rows and when the state published them.
