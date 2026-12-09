import logging

from django.core.mail import mailers
from django.db import transaction
from django.utils import timezone

from .models import HotLeadMaster
from .platform_email_templates import render_email
from .transactional_email import transactional_email


logger = logging.getLogger(__name__)
BATCH_SIZE = 25
MAX_ATTEMPTS = 3


def send_hot_lead_confirmations(platform):
    status = HotLeadMaster.ConfirmationStatus
    pending = HotLeadMaster.objects.filter(confirmation_status=status.PENDING)
    lead_ids = list(pending.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])

    for lead_id in lead_ids:
        with transaction.atomic():
            lead = pending.select_for_update().filter(pk=lead_id).first()
            if lead is None:
                continue

            try:
                subject, body = render_email(
                    platform.hot_lead_confirmation_subject,
                    platform.hot_lead_confirmation_body,
                    lead_reference=lead.reference,
                    enquiry_type=lead.get_subject_display(),
                    business_type=lead.get_business_display(),
                )
                message = transactional_email(
                    subject=subject,
                    body=body,
                    recipient=lead.email,
                    heading="We received your enquiry",
                    kind="contact_enquiry",
                    detail_rows=(
                        ("Reference", lead.reference),
                        ("Enquiry", lead.get_subject_display()),
                    ),
                )
                delivered = mailers.default.send_messages([message]) == 1
            except Exception as exc:
                logger.warning("Hot lead %s confirmation failed (%s).", lead_id, type(exc).__name__)
                delivered = False
            else:
                if not delivered:
                    logger.warning("Hot lead %s confirmation was not accepted.", lead_id)

            lead.confirmation_attempts += 1
            if delivered:
                lead.confirmation_status = status.SENT
                lead.confirmation_sent_at = timezone.now()
            elif lead.confirmation_attempts >= MAX_ATTEMPTS:
                lead.confirmation_status = status.FAILED
            lead.save(update_fields=("confirmation_attempts", "confirmation_status", "confirmation_sent_at"))
