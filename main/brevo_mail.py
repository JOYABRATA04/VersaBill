from email.utils import parseaddr

import requests
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend
from django.core.validators import validate_email


class BrevoDeliveryError(RuntimeError):
    """An email could not be confirmed as accepted by Brevo."""


class BrevoDeliveryUncertain(BrevoDeliveryError):
    """Sending may have succeeded before the response was lost."""


def _address(value):
    name, email = parseaddr(value)
    validate_email(email)
    return {"name": name, "email": email} if name else {"email": email}


class BrevoEmailBackend(BaseEmailBackend):
    """Send Minty transactional emails over HTTPS."""

    def __init__(self, api_key, timeout=5, **kwargs):
        super().__init__(**kwargs)
        if not api_key or timeout <= 0:
            raise ImproperlyConfigured("Brevo requires an API key and a positive timeout.")
        self.api_key = api_key
        self.timeout = timeout

    def send_messages(self, email_messages):
        sent = 0
        with requests.Session() as session:
            session.headers["api-key"] = self.api_key
            for message in email_messages or ():
                if not message.recipients():
                    continue
                try:
                    self._send(session, message)
                except BrevoDeliveryError:
                    if not self.fail_silently:
                        raise
                else:
                    sent += 1
        return sent

    def _send(self, session, message):
        if (
            not message.to or message.cc or message.bcc or message.reply_to
            or message.attachments
            or message.extra_headers or message.content_subtype != "plain"
        ):
            raise BrevoDeliveryError("Brevo requires a plain-text body and To recipients.")
        alternatives = getattr(message, "alternatives", ())
        if alternatives and (len(alternatives) != 1 or alternatives[0].mimetype != "text/html"):
            raise BrevoDeliveryError("Brevo supports a single HTML alternative.")
        payload = {
            "sender": _address(message.from_email),
            "to": [_address(recipient) for recipient in message.to],
            "subject": message.subject,
            "textContent": message.body,
        }
        if alternatives:
            payload["htmlContent"] = alternatives[0].content
        try:
            response = session.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise BrevoDeliveryUncertain("Brevo request failed.") from None
        if response.status_code >= 500:
            raise BrevoDeliveryUncertain("Brevo could not confirm delivery.")
        if response.status_code != 201:
            raise BrevoDeliveryError(f"Brevo rejected the request (HTTP {response.status_code}).")
        try:
            message_id = response.json().get("messageId")
        except (ValueError, AttributeError):
            message_id = None
        if not message_id:
            raise BrevoDeliveryUncertain("Brevo response did not confirm message acceptance.")
