"""Email that must arrive once: queued in the same transaction as the reason for it.

Queueing the same `key` twice does nothing. If the connection drops at a point where the
message may or may not have gone, it is marked 'unknown' and the owner decides, because
sending again could be a duplicate and staying quiet could be a missed alert.
"""
import logging
import os
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import mailer, status

log = logging.getLogger(__name__)
DISCLAIMER = ("This is not proof of coverage. State records do not show whether you are an additional insured, "
              "or whether a policy covers a given job. Ask for a certificate when it matters.")

templates = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                        autoescape=select_autoescape(), trim_blocks=True, lstrip_blocks=True)
templates.globals["DISCLAIMER"] = DISCLAIMER
templates.filters.update(day=status.fmt, clock=status.clock)


def app_url():
    return os.environ.get("APP_URL", "http://127.0.0.1:8000").rstrip("/")


def render(template, **context):
    context["app_url"] = app_url()
    return (templates.get_template(f"email/{template}.txt").render(context),
            templates.get_template(f"email/{template}.html").render(context))


def queue(c, key, to, subject, template, customer_id=None, **context):
    """Returns the new email's id, or None if this key was queued before."""
    text, html = render(template, **context)
    row = c.execute("""insert into emails (customer_id, dedupe_key, to_address, subject, body_text, body_html)
                       values (%s, %s, %s, %s, %s, %s) on conflict (dedupe_key) do nothing returning id""",
                    (customer_id, key, to, subject, text, html)).fetchone()
    return row and row["id"]


def tell_owner(c, key, subject, *paragraphs):
    log.error("owner notice: %s: %s", subject, " ".join(paragraphs))
    if owner := os.environ.get("OWNER_EMAIL"):
        queue(c, f"owner:{key}", owner, f"[Sub Watch] {subject}", "simple", paragraphs=paragraphs)


def flush(connect, now):
    """Send what is queued. Safe to run from two places at once: each email is claimed first."""
    if not mailer.configured():
        return
    with connect() as c:
        for lost in c.execute("""update emails set status = 'unknown', error = 'stopped while sending'
                                 where status = 'sending' and claimed_at < clock_timestamp() - interval '10 minutes'
                                 returning id, to_address""").fetchall():
            _tell_unknown(c, lost)
        ids = [r["id"] for r in c.execute("select id from emails where status = 'queued' order by id")]
    for email_id in ids:
        with connect() as c:
            mail = c.execute("""update emails set status = 'sending', claimed_at = clock_timestamp()
                                where id = %s and status = 'queued' returning *""", (email_id,)).fetchone()
        if mail is None:
            continue    # someone else has it
        outcome, error = "sent", ""
        try:
            mailer.send(mail["to_address"], mail["subject"], mail["body_text"], mail["body_html"])
        except mailer.Refused as e:
            outcome, error = "refused", str(e)
        except mailer.NotSent as e:
            outcome, error = "queued", str(e)   # try again next time
        except Exception as e:
            outcome, error = "unknown", f"{type(e).__name__}: {e}"
        with connect() as c:
            c.execute("update emails set status = %s, error = %s, sent_at = case when %s = 'sent' then %s end where id = %s",
                      (outcome, error[:500], outcome, now, email_id))
            if outcome == "refused" and not mail["dedupe_key"].startswith("owner:"):
                tell_owner(c, f"refused:{email_id}", "An email was refused",
                           f"Email {email_id} to {mail['to_address']} was refused for good: {error[:300]}",
                           "The customer has not received it.")
            elif outcome == "unknown":
                _tell_unknown(c, mail)


def _tell_unknown(c, mail):
    tell_owner(c, f"unknown:{mail['id']}", "An email may not have arrived",
               f"The connection dropped while sending email {mail['id']} to {mail['to_address']}. It may or may not "
               "have gone, so it was not sent again.",
               f"To send it again: python -m app.jobs resend {mail['id']}")
