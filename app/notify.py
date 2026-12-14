"""Mail on problems. Configured via SMTP_HOST, SMTP_PORT (587; 465 = SSL), SMTP_USER, SMTP_PASSWORD,
NOTIFY_TO, NOTIFY_FROM (default SMTP_USER). Disabled unless SMTP_HOST and NOTIFY_TO are set."""
import os
import smtplib
import ssl
from email.message import EmailMessage

BAD = {"warnung", "blockiert", "fehler"}


def enabled():
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("NOTIFY_TO"))


def should_notify(prev, status):
    """Only on a change, so a job that keeps failing every minute sends one mail, not one per run.
    prev is the job's previous status (None for its first run)."""
    # ponytail: a job flapping between ok and warnung mails on every change; add a cooldown if that happens
    if status in BAD:
        return status != prev
    return prev in BAD  # recovered


def send(subject, body):
    env = os.environ.get
    port = int(env("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(env("SMTP_HOST"), port, context=ctx, timeout=30)
    else:
        s = smtplib.SMTP(env("SMTP_HOST"), port, timeout=30)
        s.starttls(context=ctx)  # never send the SMTP password in clear text
    with s:
        if env("SMTP_USER"):
            s.login(env("SMTP_USER"), env("SMTP_PASSWORD", ""))
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = env("NOTIFY_FROM") or env("SMTP_USER")
        msg["To"] = env("NOTIFY_TO")
        msg.set_content(body)
        s.send_message(msg)
