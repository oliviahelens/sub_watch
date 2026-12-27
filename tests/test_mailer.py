"""Which mail server errors are safe to retry."""
import smtplib

import pytest

from app import mailer


@pytest.mark.parametrize("step, error, kind", [
    ("connect", ConnectionRefusedError(), mailer.NotSent),
    ("connect", TimeoutError(), mailer.NotSent),
    ("login", smtplib.SMTPAuthenticationError(535, b"bad key"), mailer.NotSent),    # our mistake, not the customer's
    ("send", smtplib.SMTPRecipientsRefused({"a@b.co": (550, b"no such user")}), mailer.Refused),
    ("send", smtplib.SMTPRecipientsRefused({"a@b.co": (451, b"try later")}), mailer.NotSent),
    ("send", smtplib.SMTPDataError(550, b"daily sending limit exceeded"), mailer.NotSent),
    ("send", smtplib.SMTPSenderRefused(550, b"sender not verified", "x@example.com"), mailer.NotSent),
    ("send", smtplib.SMTPDataError(421, b"busy"), mailer.NotSent),
    ("send", smtplib.SMTPServerDisconnected("closed"), smtplib.SMTPServerDisconnected),     # may have gone
    ("send", TimeoutError(), TimeoutError),                                                 # may have gone
])
def test_smtp_errors(monkeypatch, step, error, kind):
    closed = []

    def maybe(name):
        if name == step:
            raise error

    class Server:
        def __init__(self, *args, **kwargs): maybe("connect")
        def starttls(self): pass
        def login(self, *args): maybe("login")
        def send_message(self, message): maybe("send")
        def close(self): closed.append(True)

    monkeypatch.delenv("MAIL_OUTBOX", raising=False)
    for name, value in {"SMTP_HOST": "mail.example.com", "SMTP_USER": "u", "SMTP_PASSWORD": "p", "MAIL_FROM": "x@example.com"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(smtplib, "SMTP", Server)
    with pytest.raises(Exception) as caught:
        mailer.send("a@b.co", "s", "t", "h")
    assert caught.type is kind and bool(closed) == (step != "connect")
