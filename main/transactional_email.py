from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import URLValidator
from django.template.loader import render_to_string
from django.utils.text import normalize_newlines

# Presentation only. Message content and dispatch rules live with the callers.
EMAIL_CARDS = {
    "otp": ("Account security", ""),
    "workspace_otp": ("Account security", ""),
    "organisation_welcome": ("Organisation welcome", "Workspace details"),
    "contact_enquiry": ("Enquiry acknowledgment", "Enquiry receipt"),
    "plan_activation": ("Plan activation", "Your plan details"),
    "plan_expiry": ("Subscription reminder", "Renewal summary"),
    "plan_expired": ("Subscription expired", "Subscription summary"),
    "member_welcome": ("Team invitation", "Workspace access"),
}


def transactional_email(
    *, subject, body, recipient, heading, detail_rows=(), action_label="", otp_code="",
    sign_in_steps=(), kind="",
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

    card_label, details_heading = EMAIL_CARDS.get(kind, ("", ""))
    html = render_to_string("main/emails/transactional.html", {
        "heading": heading,
        "kind": kind,
        "card_label": card_label,
        "details_heading": details_heading,
        "paragraphs": normalize_newlines(body).split("\n\n"),
        "detail_rows": detail_rows,
        "otp_code": otp_code,
        "sign_in_steps": sign_in_steps,
        "action_label": action_label,
        "action_url": action_url,
    })
    if otp_code:
        purpose = "verification" if kind == "workspace_otp" else "sign-in"
        body = f"Your Minty {purpose} code is {otp_code}.\n\n{body}"
    if kind in ("plan_activation", "plan_expiry", "plan_expired"):
        body += "\n\n" + "\n".join(f"{label}: {value}" for label, value in detail_rows)
    if sign_in_steps:
        details = "\n".join(f"{label}: {value}" for label, value in detail_rows)
        steps = "\n".join(f"{number}. {step}" for number, step in enumerate(sign_in_steps, start=1))
        body = f"{body}\n\n{details}\n\nHow to sign in\n{steps}"
    if action_url:
        body = f"{body}\n\n{action_label}\n{action_url}"
    message = EmailMultiAlternatives(subject=subject, body=body, to=[recipient])
    message.attach_alternative(html, "text/html")
    return message
