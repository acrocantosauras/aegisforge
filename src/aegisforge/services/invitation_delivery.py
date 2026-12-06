"""Invitation delivery abstraction.

Methods (setting ``INVITATION_DELIVERY``):
  none  (default)  Nothing is sent.  The API returns the one-time token so the
                   administrator can share the link out of band.  Status is
                   reported honestly as ``not_delivered``.
  file             DEVELOPMENT ONLY outbox: writes the link to a local file.
                   Refused when ENVIRONMENT=production (config validation).
  smtp             Sends an email through the configured SMTP server.

Never logged: the token and the invitation link.  Only the method, the
invitation id and the outcome are logged.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

from aegisforge.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeliveryResult:
    method: str
    status: str  # sent | not_delivered | failed
    detail: str = ""


def build_link(settings: Settings, token: str) -> str:
    base = (settings.public_app_url or "").rstrip("/")
    # Fragment, not query: URL fragments are never sent to servers, proxies or Referer headers.
    return f"{base}/accept-invitation#token={token}"


def deliver_invitation(settings: Settings, *, invitation_id: str, email: str, org_name: str, role: str, token: str) -> DeliveryResult:
    method = (settings.invitation_delivery or "none").lower()
    try:
        if method == "none":
            return DeliveryResult("none", "not_delivered", "No delivery method configured; share the link manually.")
        if method == "file":
            return _deliver_file(settings, invitation_id, email, token)
        if method == "smtp":
            return _deliver_smtp(settings, invitation_id, email, org_name, role, token)
        return DeliveryResult(method, "failed", "Unknown delivery method")
    except Exception as exc:  # never fail invitation creation, never leak the token
        logger.error("Invitation delivery failed: invitation=%s method=%s error=%s", invitation_id, method, type(exc).__name__)
        return DeliveryResult(method, "failed", type(exc).__name__)


def _deliver_file(settings: Settings, invitation_id: str, email: str, token: str) -> DeliveryResult:
    outbox = Path(settings.invitation_outbox_dir or "invitation_outbox")
    outbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = outbox / f"{invitation_id}-{uuid.uuid4().hex[:6]}.json"
    # Create the file private from the start (0600); it contains a live secret.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"to": email, "link": build_link(settings, token)}, fh)
    logger.info("Invitation written to dev outbox: invitation=%s", invitation_id)
    return DeliveryResult("file", "sent", "Written to the local development outbox (not a real email).")


def _deliver_smtp(settings: Settings, invitation_id: str, email: str, org_name: str, role: str, token: str) -> DeliveryResult:
    if not settings.smtp_host or not settings.smtp_from:
        return DeliveryResult("smtp", "failed", "SMTP is not configured (SMTP_HOST / SMTP_FROM)")
    msg = EmailMessage()
    msg["Subject"] = f"You have been invited to {org_name} on AegisForge"
    msg["From"] = settings.smtp_from
    msg["To"] = email
    msg.set_content(
        f"You have been invited to join {org_name} as {role}.\n\n"
        f"Accept the invitation (single use, expires soon):\n{build_link(settings, token)}\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=ssl.create_default_context())
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(msg)
    logger.info("Invitation emailed: invitation=%s", invitation_id)
    return DeliveryResult("smtp", "sent")
