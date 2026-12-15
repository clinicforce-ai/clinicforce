"""Send patient upload links from a clinic staff member's Workspace mailbox.

The service account has only gmail.send delegated scope. Google accepts a
message before delivery; a transport timeout after POST has unknown outcome.
"""

from __future__ import annotations

import base64
import html
import json
import os
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from app.core.clinic_email import _address


SCOPE = "https://www.googleapis.com/auth/gmail.send"


class _ShortRequest(Request):
    def __call__(self, *args, **kwargs):
        kwargs.setdefault('timeout', 10)
        return super().__call__(*args, **kwargs)


class GmailSendError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


def _settings() -> tuple[dict, str]:
    domain = os.getenv("CLINIC_GMAIL_DOMAIN", "").strip().lower().lstrip("@")
    raw = os.getenv("CLINIC_GMAIL_SERVICE_ACCOUNT_JSON", "")
    if not domain or not raw:
        raise GmailSendError("Clinic Gmail sending is not configured.")
    try:
        info = json.loads(raw)
    except (TypeError, ValueError):
        raise GmailSendError("Clinic Gmail sending is not configured.") from None
    if not isinstance(info, dict) or info.get("type") != "service_account" or not info.get("client_email") or not info.get("private_key"):
        raise GmailSendError("Clinic Gmail sending is not configured.")
    return info, domain


def configured() -> bool:
    try:
        _settings()
        return True
    except GmailSendError:
        return False


def sender_for_staff(login_email: str) -> str:
    _, domain = _settings()
    try:
        sender = _address(login_email.strip().lower())
    except ValueError:
        raise GmailSendError("The staff login must be a clinic Google Workspace email address.") from None
    if sender.rsplit("@", 1)[1] != domain:
        raise GmailSendError("This staff login is outside the clinic's Google Workspace domain.")
    return sender


def message(*, sender: str, recipient: str, clinic_name: str, link_url: str) -> EmailMessage:
    """An accessible, narrow Gmail layout with a plain-text fallback."""
    sender, recipient = _address(sender), _address(recipient)
    parsed = urlsplit(link_url)
    base = urlsplit(os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"))
    if (parsed.scheme, parsed.netloc) != (base.scheme, base.netloc) or not link_url.startswith(base.geturl() + "/"):
        raise ValueError("Invalid clinic link.")
    clinic_name = clinic_name.strip()
    if not clinic_name or len(clinic_name) > 200 or any(ord(char) < 32 for char in clinic_name):
        raise ValueError("Invalid clinic name.")
    subject = f"Upload your insurance card for {clinic_name}"
    text = (f"{clinic_name} has requested a copy of your insurance card.\n\n"
            f"Open your private upload link:\n{link_url}\n\n"
            "This link expires in 72 hours and accepts one submission. No ClinicForce account is needed. "
            "Do not forward the link or reply with insurance information. "
            "If you did not expect this request, contact the clinic directly.")
    safe_clinic = html.escape(clinic_name, quote=True)
    safe_url = html.escape(link_url, quote=True)
    logo = html.escape(base.geturl() + "/clinicforce-logo.png", quote=True)
    body = f"""<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f3f7fb;color:#193246;font-family:Arial,Helvetica,sans-serif;">
<table role="presentation" cellspacing="0" cellpadding="0" border="0" width="100%" style="background:#f3f7fb;"><tr><td align="center" style="padding:28px 16px;">
<table role="presentation" cellspacing="0" cellpadding="0" border="0" width="100%" style="max-width:560px;background:#ffffff;border:1px solid #dce7ef;border-radius:16px;">
<tr><td style="padding:30px 30px 18px;text-align:center;"><img src="{logo}" width="58" height="50" alt="ClinicForce" style="display:block;width:58px;height:50px;margin:0 auto 12px;border:0;"><span style="font-size:17px;font-weight:700;letter-spacing:.2px;color:#123c5a;">ClinicForce</span></td></tr>
<tr><td style="padding:8px 30px 0;"><p style="margin:0 0 10px;font-size:13px;font-weight:700;letter-spacing:1px;text-transform:uppercase;color:#1677af;">A request from {safe_clinic}</p><h1 style="margin:0 0 18px;font-size:26px;line-height:1.25;color:#123c5a;">Please upload your insurance card</h1><p style="margin:0;font-size:16px;line-height:1.6;color:#314b60;">Use this private link to send a clear photo or PDF of your card. You do not need a ClinicForce account.</p></td></tr>
<tr><td style="padding:28px 30px;text-align:center;"><a href="{safe_url}" style="display:block;padding:16px 20px;border-radius:10px;background:#0879bd;color:#ffffff;text-decoration:none;font-size:16px;font-weight:700;line-height:1.4;">Upload insurance card</a></td></tr>
<tr><td style="padding:0 30px 24px;"><p style="margin:0 0 10px;font-size:14px;line-height:1.55;color:#496277;">The link expires in 72 hours and accepts one submission. If the button does not work, copy this address into your browser:</p><p style="margin:0;font-size:13px;line-height:1.6;word-break:break-all;"><a href="{safe_url}" style="color:#075e96;">{safe_url}</a></p></td></tr>
<tr><td style="padding:20px 30px;border-top:1px solid #e5edf3;background:#f8fbfd;border-radius:0 0 16px 16px;"><p style="margin:0;font-size:13px;line-height:1.55;color:#51687a;">Please do not forward this link or reply with card details. If you were not expecting this request, contact {safe_clinic} directly.</p></td></tr>
</table></td></tr></table></body></html>"""
    mail = EmailMessage()
    mail["From"] = f"ClinicForce <{sender}>"
    mail["To"] = recipient
    mail["Reply-To"] = sender
    mail["Subject"] = subject
    mail.set_content(text)
    mail.add_alternative(body, subtype="html")
    return mail


def send(*, sender: str, recipient: str, clinic_name: str, link_url: str) -> str:
    """Return Gmail's accepted message ID; never retry an uncertain POST."""
    info, _ = _settings()
    sender = sender_for_staff(sender)
    mail = message(sender=sender, recipient=recipient, clinic_name=clinic_name, link_url=link_url)
    try:
        credentials = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE]).with_subject(sender)
        credentials.refresh(_ShortRequest())
    except (GoogleAuthError, ValueError, KeyError, TypeError):
        raise GmailSendError("Clinic Gmail authorization failed. Ask the Workspace administrator to check Gmail delegation.") from None
    raw = base64.urlsafe_b64encode(mail.as_bytes()).decode("ascii")
    try:
        response = httpx.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                              headers={"Authorization": f"Bearer {credentials.token}"},
                              json={"raw": raw}, timeout=15.0)
    except httpx.HTTPError:
        raise GmailSendError("Gmail's send result could not be confirmed. Check the staff Sent folder before trying again.", uncertain=True) from None
    if response.status_code >= 500:
        raise GmailSendError("Gmail's send result could not be confirmed. Check the staff Sent folder before trying again.", uncertain=True)
    if response.is_error:
        raise GmailSendError("Gmail rejected this email. Check the staff Gmail connection and sending limits.")
    try:
        message_id = response.json().get("id")
    except ValueError:
        message_id = None
    if not isinstance(message_id, str) or not message_id:
        raise GmailSendError("Gmail's send result could not be confirmed. Check the staff Sent folder before trying again.", uncertain=True)
    return message_id
