"""Plain-text e-mail from the service mailbox (SMTP_* env vars on Render)."""

import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)


def configured() -> bool:
    return bool(os.environ.get("SMTP_PASSWORD"))


def send_text(to_email: str, subject: str, body: str) -> bool:
    """True if the mail server took the message. Never raises.
    Blocking: call it from a worker thread, not from the event loop."""
    if not configured():
        logger.warning(f"SMTP_PASSWORD not set, e-mail not sent: {subject}")
        return False
    user = os.environ.get("SMTP_USER", "info@pomogaika.info")
    try:
        msg = MIMEMultipart()
        msg["From"] = user
        msg["To"] = to_email
        # A line break in a header (an article title, say) would make send_message raise.
        msg["Subject"] = " ".join(subject.split())
        msg.attach(MIMEText(body, "plain", "utf-8"))
        with smtplib.SMTP(os.environ.get("SMTP_HOST", "mail.pomogaika.info"),
                          int(os.environ.get("SMTP_PORT", "587")), timeout=10) as server:
            server.starttls()
            server.login(user, os.environ["SMTP_PASSWORD"])
            server.send_message(msg)
        return True
    except Exception as e:
        logger.error(f"E-mail '{subject}' failed: {type(e).__name__}: {e}")
        return False
