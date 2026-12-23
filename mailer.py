"""E-mail from the service mailbox (SMTP_* env vars on Render): plain text, optionally a photo."""

import logging
import os
import smtplib
from typing import Optional
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

logger = logging.getLogger(__name__)


def configured() -> bool:
    return bool(os.environ.get("SMTP_PASSWORD"))


MAX_IMAGE = 8 * 1024 * 1024
_EXTENSIONS = {"jpeg": "jpg", "png": "png", "webp": "webp"}


def fetch_image(url: str) -> Optional[tuple[bytes, str]]:
    """(bytes, "jpeg" | "png" | "webp") of a photo to attach, or None. Never raises. Blocking."""
    try:
        with requests.get(url, timeout=15, stream=True) as r:
            r.raise_for_status()
            kind = r.headers.get("Content-Type", "").split(";")[0].strip().lower().removeprefix("image/")
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > MAX_IMAGE:
                    raise ValueError("photo is over 8 MB")
        if kind not in _EXTENSIONS or not data:
            raise ValueError(f"not a photo: {kind!r}, {len(data)} bytes")
        return data, kind
    except Exception as e:
        logger.warning(f"Photo for the e-mail not loaded: {type(e).__name__}: {e}")
        return None


def send_text(to_email: str, subject: str, body: str, image: Optional[tuple[bytes, str]] = None) -> bool:
    """True if the mail server took the message. `image` (see fetch_image) goes as a file.
    Never raises. Blocking: call it from a worker thread, not from the event loop."""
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
        if image:
            data, kind = image
            part = MIMEImage(data, _subtype=kind)
            part.add_header("Content-Disposition", "attachment", filename=f"photo.{_EXTENSIONS[kind]}")
            msg.attach(part)
        with smtplib.SMTP(os.environ.get("SMTP_HOST", "mail.pomogaika.info"),
                          int(os.environ.get("SMTP_PORT", "587")), timeout=10) as server:
            server.starttls()
            server.login(user, os.environ["SMTP_PASSWORD"])
            server.send_message(msg)
        return True
    except Exception as e:
        logger.error(f"E-mail '{subject}' failed: {type(e).__name__}: {e}")
        return False
