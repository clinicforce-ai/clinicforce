"""Send one insurance-card upload request through SES from the staff login address."""

from __future__ import annotations

import html
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core import clinic_email


class CardEmailError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


def staff_sender(login: str) -> str:
    domain = os.getenv('CLINIC_CARD_EMAIL_DOMAIN', '').strip().lower().lstrip('@')
    if not domain or '@' in domain:
        raise CardEmailError('Staff insurance-card email is not configured for this clinic.')
    try:
        sender = clinic_email._address(login.strip().lower())
    except ValueError:
        raise CardEmailError('Sign in with your clinic staff email to send a card request.') from None
    if sender.rsplit('@', 1)[1] != domain:
        raise CardEmailError('Your staff email is outside the verified clinic sender domain.')
    return sender


def send(*, sender: str, recipient: str, clinic_name: str, link_url: str) -> str:
    """Return the accepted SES message ID; an uncertain result is never retried."""
    sender = staff_sender(sender)
    try:
        recipient = clinic_email._address(recipient)
        message = clinic_email.link_message(clinic_name=clinic_name, link_url=link_url)
    except ValueError:
        raise CardEmailError('The card request email or private link is invalid.') from None
    safe_clinic = html.escape(clinic_name, quote=True)
    safe_link = html.escape(link_url, quote=True)
    body = (f'<html><body style="font-family:Arial,sans-serif;color:#193246">'
            f'<h1>Please upload your insurance card</h1>'
            f'<p>{safe_clinic} has requested a copy of your card. No account is needed.</p>'
            f'<p><a href="{safe_link}" style="background:#0879bd;color:white;padding:14px 20px;display:inline-block">Upload insurance card</a></p>'
            f'<p>If the button does not work, copy this private link: <a href="{safe_link}">{safe_link}</a></p>'
            '<p>The link expires in 72 hours and accepts one submission. Do not forward it or reply with card details. '
            'If you did not expect this request, contact the clinic directly.</p></body></html>')
    try:
        client = boto3.client('sesv2', region_name=os.getenv('CLINIC_EMAIL_REGION') or os.getenv('AWS_REGION', 'us-east-1'),
                              config=Config(connect_timeout=3, read_timeout=10, retries={'total_max_attempts': 1}))
        response = client.send_email(
            FromEmailAddress=sender, Destination={'ToAddresses': [recipient]}, ReplyToAddresses=[sender],
            Content={'Simple': {'Subject': {'Data': message['subject'], 'Charset': 'UTF-8'},
                                'Body': {'Text': {'Data': message['body'], 'Charset': 'UTF-8'},
                                         'Html': {'Data': body, 'Charset': 'UTF-8'}}}})
    except ClientError as exc:
        status = exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 500)
        if isinstance(status, int) and status < 500:
            raise CardEmailError('SES rejected this card request. Check the staff sender and recipient address.') from None
        raise CardEmailError('The email result is unknown. Check SES activity before trying again.', uncertain=True) from None
    except BotoCoreError:
        raise CardEmailError('The email result is unknown. Check SES activity before trying again.', uncertain=True) from None
    message_id = response.get('MessageId')
    if not isinstance(message_id, str) or not message_id:
        raise CardEmailError('The email result is unknown. Check SES activity before trying again.', uncertain=True)
    return message_id
