import logging

from django.core.mail import mailers

from .email_delivery import State, attempt_delivery, due_sources, send_platform_mail
from .models import HotLeadMaster
from .platform_email_templates import render_email
from .transactional_email import transactional_email


logger = logging.getLogger(__name__)
BATCH_SIZE = 25


def send_hot_lead_confirmations(platform):
    status = HotLeadMaster.ConfirmationStatus
    pending = HotLeadMaster.objects.filter(confirmation_status=status.PENDING)
    batch = list(due_sources(pending, "contact").only(
        "email", "reference", "subject", "business",
    ).order_by("pk")[:BATCH_SIZE])
    for lead in batch:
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

        def reconcile(delivery_state, attempts, completed_at):
            updates = {"confirmation_attempts": attempts}
            if delivery_state == State.ACCEPTED:
                updates.update(confirmation_status=status.SENT, confirmation_sent_at=completed_at)
            elif delivery_state in (State.FAILED, State.UNCERTAIN):
                updates["confirmation_status"] = status.FAILED
            pending.filter(pk=lead.pk).update(**updates)

        result = attempt_delivery(kind="contact", source_id=lead.pk, message=message,
                                  send=lambda messages: send_platform_mail(mailers, messages), reconcile=reconcile)
        if result is not None and result != State.ACCEPTED:
            logger.warning("Hot lead %s delivery state %s.", lead.pk, result)
    return len(batch) == BATCH_SIZE
