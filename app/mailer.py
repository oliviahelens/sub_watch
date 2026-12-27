"""Send mail over SMTP, which every transactional email provider supports.

Set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD and MAIL_FROM. For local work,
set MAIL_OUTBOX to a folder instead and messages are written there as .eml files.
"""
import os
import re
import smtplib
import uuid
from email.message import EmailMessage
from pathlib import Path


class NotSent(Exception):
    """The message was definitely not accepted, so trying again cannot send it twice."""


class Refused(NotSent):
    """The mail server rejected this address for good."""


def configured():
    return bool(os.environ.get("MAIL_OUTBOX") or (os.environ.get("SMTP_HOST") and os.environ.get("MAIL_FROM")))


def valid_address(address):
    return len(address) <= 254 and re.fullmatch(r"[^@\s,;<>\"]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", address) is not None


def send(to, subject, text, html):
    message = EmailMessage()
    message["To"], message["Subject"] = to, subject
    message["From"] = os.environ.get("MAIL_FROM", "reports@localhost")
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    if outbox := os.environ.get("MAIL_OUTBOX"):
        Path(outbox).mkdir(parents=True, exist_ok=True)
        (Path(outbox) / f"{uuid.uuid4()}.eml").write_bytes(bytes(message))
        return
    try:
        smtp = smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=20)
    except (OSError, smtplib.SMTPException) as error:
        raise NotSent(f"could not connect: {error}") from error
    try:
        try:
            smtp.starttls()
            if user := os.environ.get("SMTP_USER"):
                smtp.login(user, os.environ["SMTP_PASSWORD"])
        except (OSError, smtplib.SMTPException) as error:
            raise NotSent(f"could not log in: {error}") from error
        try:
            smtp.send_message(message)
        except smtplib.SMTPRecipientsRefused as error:
            codes = [code for code, _ in error.recipients.values()]
            raise (Refused if all(c >= 500 for c in codes) else NotSent)(str(error)) from error
        except smtplib.SMTPResponseException as error:
            # The sender or the message was refused: often our account's limit or setup, so keep trying.
            raise NotSent(str(error)) from error
        # Anything else, such as a dropped connection, is left to rise: it may have been sent.
    finally:
        smtp.close()
