# Sub Watch (working name)

Paste Washington contractor license numbers, see what state records show for license,
insurance and bond. Phase 1: a free checker with no accounts.

What we know about the state's data, including its traps, is in [docs/data.md](docs/data.md).

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
```

```bash
MAIL_OUTBOX=out/mail .venv/bin/uvicorn app.main:app --reload
```

```bash
.venv/bin/python -m pytest
```

Set `TEST_DATABASE_URL` to an empty Postgres database to include the database test. It
drops and recreates its tables.

## Settings

| Variable | Without it |
|---|---|
| `DATABASE_URL` (Postgres) | Checks are not counted and the monitoring offer is hidden |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM` | The email option is hidden |
| `MAIL_OUTBOX` | For local work: writes emails to this folder instead of sending |

Run **one worker process**: rate limits and recent reports are held in memory. Behind a
reverse proxy, add `--proxy-headers --forwarded-allow-ips <proxy address>`, or every
visitor will share one rate limit.

## Layout

- `app/status.py`: turns records into statuses. No network, no clock. Start here.
- `app/feed.py`: reads data.wa.gov and rejects half-loaded or missing data.
- `app/main.py`: the page, email and monitoring-interest forms.
- `scripts/`: Phase 0 measurements and test fixture capture.
