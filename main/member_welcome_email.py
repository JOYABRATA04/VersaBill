"""Deliver organisation member invitations through the platform email worker."""

import logging

from django.core.mail import mailers
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import formats, timezone

from .models import MemberWelcomeEmail, OrganisationMembershipMaster, UserOutletAssignmentMaster
from .platform_email_templates import render_email
from .transactional_email import transactional_email


logger = logging.getLogger(__name__)
BATCH_SIZE = 10
MAX_ATTEMPTS = 3

SIGN_IN_STEPS = (
    "Open the Minty sign-in page and choose I’m staff.",
    "Enter the Organisation ID and sign-in email shown above.",
    "Accept the Terms of Service and acknowledge the Privacy Policy. Select Send sign-in code.",
    "Enter the six-digit code sent to your inbox to open your workspace.",
)


def _eligible_membership(job, now):
    valid_outlet = UserOutletAssignmentMaster.objects.filter(
        membership_id=OuterRef("pk"),
        is_active=True,
        outlet__is_active=True,
        outlet__organisation_id=OuterRef("organisation_id"),
    )
    return (
        OrganisationMembershipMaster.objects.filter(
            Q(is_active=True) | Q(invitation_expires_at__gt=now),
            pk=job.membership_id,
            organisation__is_active=True,
            role__organisation_id=F("organisation_id"),
            user__is_active=True,
            user__is_staff=False,
            user__is_superuser=False,
        )
        .filter(Exists(valid_outlet))
        .select_related("organisation", "role", "user")
        .first()
    )


def _build_message(platform, job, member):
    details = [
        ("Organisation", member.organisation.name),
        ("Organisation ID", member.organisation.organisation_id),
        ("Your role", member.role.name),
        ("Sign-in email", job.recipient),
    ]
    if not member.is_active:
        deadline = formats.date_format(timezone.localtime(member.invitation_expires_at), "j M Y, g:i A T")
        details.append(("Accept invitation by", deadline))

    subject, body = render_email(
        platform.member_welcome_email_subject,
        platform.member_welcome_email_body,
        member_name=member.staff_name,
        organisation_name=member.organisation.name,
        organisation_id=member.organisation.organisation_id,
        role_name=member.role.name,
        member_email=job.recipient,
    )
    return transactional_email(
        subject=subject,
        body=body,
        recipient=job.recipient,
        heading="You’re invited to Minty",
        kind="member_welcome",
        detail_rows=details,
        action_label="Sign in to Minty",
        sign_in_steps=SIGN_IN_STEPS,
    )


def send_member_welcome_emails(platform):
    job_ids = list(
        MemberWelcomeEmail.objects.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE]
    )
    for job_id in job_ids:
        # Serialize delivery of each queued email without locking the membership
        # or outlet records across the network request.
        with transaction.atomic():
            job = MemberWelcomeEmail.objects.select_for_update().filter(pk=job_id).first()
            if job is None:
                continue

            now = timezone.now()
            member = _eligible_membership(job, now) if job.invitation_expires_at > now else None
            if member is None or member.user.login_email != job.recipient or member.contact_email != job.recipient:
                job.delete()
                continue

            try:
                message = _build_message(platform, job, member)
                accepted = mailers.default.send_messages([message]) == 1
            except Exception as exc:
                logger.warning("Member welcome email job %s failed (%s).", job_id, type(exc).__name__)
                accepted = False
            else:
                if not accepted:
                    logger.warning("Member welcome email job %s was not accepted.", job_id)

            if accepted or job.attempts + 1 >= MAX_ATTEMPTS:
                job.delete()
            else:
                job.attempts += 1
                job.save(update_fields=["attempts"])
