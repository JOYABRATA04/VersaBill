from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import URLValidator
from django.template.loader import render_to_string
from django.utils.text import normalize_newlines


def transactional_email(
    *, subject, body, recipient, heading, detail_rows=(), action_label="", otp_code="",
):
    action_url = ""
    if action_label:
        configured_url = settings.MINTY_EMAIL_SIGN_IN_URL.strip()
        try:
            URLValidator(schemes=["https"])(configured_url)
        except ValidationError:
            pass
        else:
            action_url = configured_url

    html = render_to_string("main/emails/transactional.html", {
        "heading": heading,
        "paragraphs": normalize_newlines(body).split("\n\n"),
        "detail_rows": detail_rows,
        "otp_code": otp_code,
        "action_label": action_label,
        "action_url": action_url,
    })
    if otp_code:
        body = f"Your Minty sign-in code is {otp_code}.\n\n{body}"
    if action_url:
        body = f"{body}\n\n{action_label}\n{action_url}"
    message = EmailMultiAlternatives(subject=subject, body=body, to=[recipient])
    message.attach_alternative(html, "text/html")
    return message
