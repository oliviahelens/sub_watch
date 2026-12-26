"""Sign in by emailed link. No passwords. Only hashes of links and cookies are stored."""
import hashlib
import secrets
from datetime import timedelta

from . import mailer, outbox

LINK_LIFE = timedelta(minutes=15)
SESSION_LIFE = timedelta(days=30)


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def send_link(connect, email, licenses, now):
    """The link holds a secret, so this goes straight out and is not kept in the emails table."""
    token = secrets.token_urlsafe(32)
    with connect() as c:
        c.execute("insert into signin_tokens (token_hash, email, licenses, expires_at) values (%s, %s, %s, %s)",
                  (_hash(token), email.lower(), licenses, now + LINK_LIFE))
    text, html = outbox.render("simple", paragraphs=[
        "Use this link to sign in to Sub Watch. It works once and lasts 15 minutes.",
        "If you did not ask for it, ignore this email."],
        button=("Sign in", f"{outbox.app_url()}/signin/{token}"))
    mailer.send(email, "Sign in to Sub Watch", text, html)


def use_link(connect, token, now):
    """Returns (session token, customer id, licenses to add), or None if the link is no good."""
    with connect() as c:
        link = c.execute("""update signin_tokens set used_at = %s
                            where token_hash = %s and used_at is null and expires_at > %s returning *""",
                         (now, _hash(token), now)).fetchone()
        if link is None:
            return None
        customer = c.execute("""insert into customers (email, created_at) values (%s, %s)
                                on conflict (email) do update set email = excluded.email returning id""",
                             (link["email"], now)).fetchone()
        session = secrets.token_urlsafe(32)
        c.execute("insert into sessions (token_hash, customer_id, expires_at) values (%s, %s, %s)",
                  (_hash(session), customer["id"], now + SESSION_LIFE))
    return session, customer["id"], link["licenses"]


def customer_for(c, session, now):
    if not session:
        return None
    return c.execute("""select u.* from sessions s join customers u on u.id = s.customer_id
                        where s.token_hash = %s and s.expires_at > %s""", (_hash(session), now)).fetchone()


def end_session(c, session):
    c.execute("delete from sessions where token_hash = %s", (_hash(session),))
