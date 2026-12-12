"""One SES notification for a completed staff issue; no automatic retry on uncertainty."""

from __future__ import annotations

import os
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from urllib.parse import quote

import boto3
from botocore.config import Config

from app.core import clinic_email, prebooking_issue_storage as storage


MAX_ATTACHED_BYTES = 14 * 1024 * 1024
MAX_ENCODED_MESSAGE_BYTES = 20 * 1024 * 1024
MAX_EMAIL_FILE_LINES = 200
MAX_EMAIL_ATTACHMENTS = 100


def configured() -> bool:
    if not clinic_email.configured() or not os.getenv("S3_BUCKET", "").strip():
        return False
    try:
        clinic_email._address(os.getenv("PREBOOKING_ISSUE_EMAIL_RECIPIENT", ""))
    except ValueError:
        return False
    return True


def _reporter(report: dict) -> tuple[str, str | None]:
    name = str(report.get("reporter_name") or "").strip()
    if not name or any(ord(char) < 32 for char in name):
        name = "Clinic staff"
    name = name[:100]
    try:
        address = clinic_email._address(str(report.get("reporter_email") or ""))
    except ValueError:
        address = None
    return name, address


def _body(report: dict, files: list[dict], attached_ids: set[str]) -> str:
    base = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
    reporter_name, reporter_address = _reporter(report)
    lines = [
        "A ClinicForce staff member reported a pre-booking issue.",
        f"Issue reference: {report['id']}",
        f"Reported by: {reporter_name} <{reporter_address}>" if reporter_address
        else f"Reported by: {reporter_name} (email unavailable)",
        "",
        "Subject:",
        report["subject"],
        "",
        "Description:",
        report["description"],
        "",
        "Files:",
    ]
    if not files:
        lines.append("(none)")
    for item in files[:MAX_EMAIL_FILE_LINES]:
        state = "attached" if item["id"] in attached_ids else "download after signing in to ClinicForce"
        link = f"{base}/api/staff/prebooking-issues/{quote(report['id'])}/files/{quote(item['id'])}/download"
        lines.extend((f"- {item['filename']} ({state})", f"  {link}"))
    if len(files) > MAX_EMAIL_FILE_LINES:
        lines.append(f"...and {len(files) - MAX_EMAIL_FILE_LINES} more files.")
    lines.extend(("", "View all files after signing in to ClinicForce:",
                  f"{base}/api/staff/prebooking-issues/{quote(report['id'])}/view",
                  "File links require a staff account in the reporting clinic."))
    return "\n".join(lines)


def _message(report: dict, files: list[dict], attached: list[dict]) -> bytes:
    sender = clinic_email._address(os.environ["CLINIC_EMAIL_SENDER"])
    reporter_name, reporter_address = _reporter(report)
    email = EmailMessage(policy=SMTP)
    email["From"] = Address(display_name=f"{reporter_name} via ClinicForce", addr_spec=sender)
    if reporter_address:
        email["Reply-To"] = reporter_address
    email["To"] = clinic_email._address(os.environ["PREBOOKING_ISSUE_EMAIL_RECIPIENT"])
    email["Subject"] = f"Pre-booking issue: {report['subject']}"
    email.set_content(_body(report, files, {item["id"] for item in attached}))
    for item in attached:
        content = storage.open_file(item["object_key"])
        try:
            data = content.read(MAX_ATTACHED_BYTES + 1)
        finally:
            content.close()
        if len(data) != item["size_bytes"]:
            raise RuntimeError("An issue attachment changed before email construction.")
        main, sub = item["content_type"].split("/", 1)
        email.add_attachment(data, maintype=main, subtype=sub, filename=item["filename"])
    return email.as_bytes()


def send(report: dict, files: list[dict]) -> str:
    if not configured():
        raise RuntimeError("Issue email delivery is not configured.")
    selected: list[dict] = []
    budget = 0
    for item in files:
        if len(selected) >= MAX_EMAIL_ATTACHMENTS:
            break
        if budget + item["size_bytes"] <= MAX_ATTACHED_BYTES:
            selected.append(item)
            budget += item["size_bytes"]
    raw = _message(report, files, selected)
    if len(raw) > MAX_ENCODED_MESSAGE_BYTES:
        raw = _message(report, files, [])
    if len(raw) > MAX_ENCODED_MESSAGE_BYTES:
        raise RuntimeError("The issue description or file manifest is too large for email.")
    client = boto3.client("sesv2", region_name=os.getenv("CLINIC_EMAIL_REGION") or os.getenv("AWS_REGION", "us-east-1"),
                          config=Config(connect_timeout=3, read_timeout=20, retries={"total_max_attempts": 1}))
    response = client.send_email(FromEmailAddress=os.environ["CLINIC_EMAIL_SENDER"].strip(),
        Destination={"ToAddresses": [clinic_email._address(os.environ["PREBOOKING_ISSUE_EMAIL_RECIPIENT"])]},
        Content={"Raw": {"Data": raw}})
    message_id = response.get("MessageId")
    if not isinstance(message_id, str) or not message_id:
        raise RuntimeError("SES did not confirm issue email acceptance.")
    return message_id
