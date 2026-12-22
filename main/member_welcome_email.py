"""Deliver organisation member invitations through the platform email worker."""

import logging

from django.core.mail import mailers
from django.db.models import Exists, F, OuterRef, Q
from django.utils import formats, timezone

from .email_delivery import State, attempt_delivery, due_sources, send_platform_mail
from .models import MemberWelcomeEmail, OrganisationMembershipMaster, UserOutletAssignmentMaster
from .platform_email_templates import render_email
from .transactional_email import transactional_email


logger = logging.getLogger(__name__)
BATCH_SIZE = 10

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
        .only("contact_email", "is_active", "invitation_expires_at", "display_name", "role__name",
              "organisation__name", "organisation__organisation_id", "user__login_email",
              "user__first_name", "user__last_name", "user__username")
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
    now = timezone.now()
    # Retain the existing behavior of pruning revoked or expired invitations
    # even while a retry is waiting.
    pending = MemberWelcomeEmail.objects.order_by("pk")
    waiting = list(pending[:BATCH_SIZE])
    if not waiting:
        return False
    expired = list(pending.filter(invitation_expires_at__lte=now).values_list("pk", flat=True)[:100])
    if expired:
        pending.filter(pk__in=expired, invitation_expires_at__lte=now).delete()
    waiting = [job for job in waiting if job.invitation_expires_at > now]
    ready = list(due_sources(pending.filter(invitation_expires_at__gt=now), "member")[:BATCH_SIZE])
    due_ids = {job.pk for job in ready}
    for job in {job.pk: job for job in waiting + ready}.values():
        member = _eligible_membership(job, now)
        if member is None or member.user.login_email != job.recipient or member.contact_email != job.recipient:
            MemberWelcomeEmail.objects.filter(pk=job.pk).delete()
            continue

        if job.pk not in due_ids:
            continue

        def reconcile(status, attempts, completed_at):
            source = MemberWelcomeEmail.objects.filter(pk=job.pk)
            if status == State.PENDING:
                source.update(attempts=attempts)
            else:
                source.delete()

        status = attempt_delivery(
            kind="member", source_id=job.pk, message=_build_message(platform, job, member),
            send=lambda messages: send_platform_mail(mailers, messages), reconcile=reconcile,
        )
        if status is not None and status != State.ACCEPTED:
            logger.warning("Member welcome email %s delivery state %s.", job.pk, status)
    return len(ready) == BATCH_SIZE or len(expired) == 100
