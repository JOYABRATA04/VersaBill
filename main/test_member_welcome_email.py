from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    MemberWelcomeEmail,
    OrganisationMaster,
    OrganisationMembershipMaster,
    OutletMaster,
    PlatformSettingMaster,
    RoleMaster,
    SubscriptionMaster,
    UserMaster,
)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
    MINTY_EMAIL_SIGN_IN_URL="https://minty.example.org/main/auth/",
)
class MemberWelcomeEmailTests(TransactionTestCase):
    # The worker closes idle connections, so run it outside TestCase’s enclosing transaction.
    def setUp(self):
        self.organisation = OrganisationMaster.objects.create(name="Green & Grain")
        self.outlet = OutletMaster.objects.create(organisation=self.organisation, name="Counter")
        self.owner = UserMaster.objects.create_user("owner")
        owner_role = RoleMaster.objects.create(organisation=self.organisation, name="Owner", code="owner")
        self.owner_membership = OrganisationMembershipMaster.objects.create(
            organisation=self.organisation, user=self.owner, role=owner_role,
        )
        self.role = RoleMaster.objects.create(organisation=self.organisation, name="Cashier", code="cashier")
        SubscriptionMaster.objects.create(organisation=self.organisation, ends_at=timezone.now() + timedelta(days=10))
        self.platform = PlatformSettingMaster.get_settings()
        self.platform.expiry_reminder_enabled = False
        self.platform.save(update_fields=["expiry_reminder_enabled"])
        self.client.force_login(self.owner)
        session = self.client.session
        session["active_membership_id"] = self.owner_membership.pk
        session["active_outlet_id"] = self.outlet.pk
        session["otp_verified_at"] = timezone.now().timestamp()
        session.save()

    def invite_member(self):
        return self.client.post(reverse("main:create_staff"), {
            "full_name": "<strong>Asha</strong>",
            "email": "asha@example.org",
            "role_id": self.role.pk,
            "outlet_ids": [self.outlet.pk],
        }, content_type="application/json")

    def test_successful_invite_queues_one_customised_email_for_the_worker(self):
        self.platform.member_welcome_email_subject = "${organisation_name}: welcome, ${member_name}"
        self.platform.member_welcome_email_body = "Your ${role_name} workspace is ready."
        self.platform.save(update_fields=["member_welcome_email_subject", "member_welcome_email_body"])
        self.assertEqual(self.invite_member().status_code, 201)
        self.assertEqual(self.invite_member().status_code, 201)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(MemberWelcomeEmail.objects.count(), 1)
        member = MemberWelcomeEmail.objects.get().membership
        self.assertFalse(member.is_active)
        self.assertIsNotNone(member.invitation_expires_at)

        call_command("run_platform_email_worker", once=True)
        call_command("run_platform_email_worker", once=True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(MemberWelcomeEmail.objects.exists())
        message = mail.outbox[0]
        self.assertEqual(message.to, ["asha@example.org"])
        self.assertEqual(message.subject, "Green & Grain: welcome, <strong>Asha</strong>")
        html = message.alternatives[0].content
        for content in (message.body, html):
            self.assertIn(self.organisation.organisation_id, content)
            self.assertIn("asha@example.org", content)
            self.assertIn("Your Cashier workspace is ready.", content)
            self.assertIn("I’m staff", content)
            self.assertIn("six-digit code", content)
            self.assertIn("https://minty.example.org/main/auth/", content)
            self.assertIn("Accept invitation by", content)
        self.assertIn("Green &amp; Grain", html)
        member.refresh_from_db()
        self.assertFalse(member.is_active)

    def test_disabled_invites_are_not_queued_and_pending_jobs_pause(self):
        self.platform.member_welcome_email_enabled = False
        self.platform.save(update_fields=["member_welcome_email_enabled"])
        self.assertEqual(self.invite_member().status_code, 201)
        self.assertFalse(MemberWelcomeEmail.objects.exists())

        OrganisationMembershipMaster.objects.exclude(pk=self.owner_membership.pk).update(
            invitation_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.platform.member_welcome_email_enabled = True
        self.platform.save(update_fields=["member_welcome_email_enabled"])
        self.assertEqual(self.invite_member().status_code, 201)
        self.platform.member_welcome_email_enabled = False
        self.platform.save(update_fields=["member_welcome_email_enabled"])
        call_command("run_platform_email_worker", once=True)
        self.assertEqual(MemberWelcomeEmail.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_cross_organisation_role_and_unverified_requests_cannot_enqueue(self):
        other = OrganisationMaster.objects.create(name="Other shop")
        other_role = RoleMaster.objects.create(organisation=other, name="Other cashier", code="cashier")
        original_role, self.role = self.role, other_role
        self.assertEqual(self.invite_member().status_code, 400)
        self.role = original_role

        session = self.client.session
        session.pop("otp_verified_at")
        session.save()
        self.assertEqual(self.invite_member().status_code, 403)
        self.assertFalse(MemberWelcomeEmail.objects.exists())

    def test_queue_write_rollback_leaves_no_partial_membership(self):
        with patch("main.user.MemberWelcomeEmail.objects.create", side_effect=IntegrityError):
            self.assertEqual(self.invite_member().status_code, 400)
        self.assertFalse(UserMaster.objects.filter(login_email="asha@example.org").exists())
        self.assertFalse(MemberWelcomeEmail.objects.exists())

    def test_worker_retries_then_discards_a_job_when_access_is_revoked(self):
        self.assertEqual(self.invite_member().status_code, 201)
        with patch("main.member_welcome_email.mailers") as mailer:
            mailer.default.send_messages.return_value = 0
            with self.assertLogs("main.member_welcome_email", level="WARNING"):
                call_command("run_platform_email_worker", once=True)
            mailer.default.send_messages.assert_called_once()
        job = MemberWelcomeEmail.objects.get()
        self.assertEqual(job.attempts, 1)

        job.membership.outlet_assignments.update(is_active=False)
        call_command("run_platform_email_worker", once=True)
        self.assertFalse(MemberWelcomeEmail.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_worker_discards_queue_when_recipient_changes(self):
        self.assertEqual(self.invite_member().status_code, 201)
        job = MemberWelcomeEmail.objects.get()
        OrganisationMembershipMaster.objects.filter(pk=job.membership_id).update(
            contact_email="someone-else@example.org",
        )
        call_command("run_platform_email_worker", once=True)
        self.assertFalse(MemberWelcomeEmail.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_expired_invitation_is_not_sent_and_has_to_be_renewed(self):
        self.assertEqual(self.invite_member().status_code, 201)
        job = MemberWelcomeEmail.objects.get()
        deadline = timezone.now() - timedelta(seconds=1)
        MemberWelcomeEmail.objects.filter(pk=job.pk).update(invitation_expires_at=deadline)
        OrganisationMembershipMaster.objects.filter(pk=job.membership_id).update(invitation_expires_at=deadline)
        call_command("run_platform_email_worker", once=True)
        self.assertFalse(MemberWelcomeEmail.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

        self.assertEqual(self.invite_member().status_code, 201)
        call_command("run_platform_email_worker", once=True)
        self.assertEqual(len(mail.outbox), 1)

    def test_delivery_failure_stops_after_three_attempts(self):
        self.assertEqual(self.invite_member().status_code, 201)
        with patch("main.member_welcome_email.mailers") as mailer:
            mailer.default.send_messages.return_value = 0
            with self.assertLogs("main.member_welcome_email", level="WARNING"):
                for _ in range(4):
                    from .models import EmailDelivery

                    EmailDelivery.objects.update(available_at=timezone.now())
                    call_command("run_platform_email_worker", once=True)
            self.assertEqual(mailer.default.send_messages.call_count, 3)
        self.assertFalse(MemberWelcomeEmail.objects.exists())
