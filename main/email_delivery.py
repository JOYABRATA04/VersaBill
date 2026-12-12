"""Durable claims for platform mail. OTP remains on its own synchronous path."""
from datetime import timedelta
from smtplib import SMTPServerDisconnected

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .brevo_mail import BrevoDeliveryUncertain
from .models import EmailDelivery


State = EmailDelivery.State
MAX_ATTEMPTS = 3
LEASE = timedelta(minutes=5)


def send_platform_mail(registry, messages):
    if getattr(settings, "MINTY_PLATFORM_MAIL_ALIAS", "default") == "default":
        return registry.default.send_messages(messages)
    for message in messages:
        message.from_email = settings.MINTY_PLATFORM_FROM_EMAIL
    return registry["platform"].send_messages(messages)


def due_sources(query, kind):
    blocked = EmailDelivery.objects.filter(kind=kind, source_id=OuterRef("pk"), generation="").exclude(
        state=State.PENDING, available_at__lte=timezone.now(),
    )
    return query.filter(~Exists(blocked))


def expire_claims():
    now = timezone.now()
    return EmailDelivery.objects.filter(state=State.SENDING, available_at__lte=now).update(
        state=State.UNCERTAIN, updated_at=now, last_error="ClaimExpired",
    )


@transaction.atomic
def claim_delivery(kind, source_id, generation):
    now = timezone.now()
    delivery, _ = EmailDelivery.objects.select_for_update().get_or_create(
        kind=kind, source_id=source_id, generation=generation,
        defaults={"available_at": now},
    )
    if delivery.state != State.PENDING or delivery.available_at > now:
        return None
    delivery.state = State.SENDING
    delivery.available_at = now + LEASE
    delivery.attempts += 1
    delivery.save(update_fields=("state", "available_at", "attempts", "updated_at"))
    return delivery


def retry_delay(attempt):
    return timedelta(minutes=2 ** (attempt - 1))


def attempt_delivery(*, kind, source_id, message, send, reconcile, generation=""):
    delivery = claim_delivery(kind, source_id, generation)
    if delivery is None:
        return None
    error = ""
    status = State.FAILED if delivery.attempts >= MAX_ATTEMPTS else State.PENDING
    try:
        accepted = send([message]) == 1
    except (TimeoutError, SMTPServerDisconnected, BrevoDeliveryUncertain) as exc:
        accepted = False
        status = State.UNCERTAIN
        error = type(exc).__name__
    except Exception as exc:
        accepted = False
        error = type(exc).__name__
    else:
        error = "" if accepted else "NotAccepted"

    if accepted:
        status = State.ACCEPTED
    now = timezone.now()
    available_at = now + retry_delay(delivery.attempts) if status == State.PENDING else now
    with transaction.atomic():
        updated = EmailDelivery.objects.filter(pk=delivery.pk, attempts=delivery.attempts).filter(
            Q(state=State.SENDING) | Q(state=State.UNCERTAIN, last_error="ClaimExpired"),
        ).update(state=status, available_at=available_at, last_error=error, updated_at=now)
        if updated:
            reconcile(status, delivery.attempts, now)
    return status
