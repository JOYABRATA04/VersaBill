from datetime import time
from time import sleep

from django.core.mail import mailers
from django.core.management import BaseCommand, CommandError, call_command
from django.db import close_old_connections
from django.utils import timezone

from main.email_delivery import State, attempt_delivery, due_sources, expire_claims, send_platform_mail
from main.hot_lead_email import send_hot_lead_confirmations
from main.member_welcome_email import send_member_welcome_emails
from main.models import OrganisationMaster, PlatformSettingMaster
from main.platform_email_templates import render_email
from main.transactional_email import transactional_email


class Command(BaseCommand):
    help = "Send queued organisation, member and contact emails, and run expiry reminders from noon."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process one cycle and exit.")

    def handle(self, *args, **options):
        last_reminder_date = None
        while True:
            try:
                close_old_connections()
                last_reminder_date = self.process_emails(last_reminder_date)
            except Exception as exc:
                if options["once"]:
                    raise
                self.stderr.write(f"Platform email cycle failed ({type(exc).__name__}). Retrying in one minute.")
            finally:
                close_old_connections()

            if options["once"]:
                return
            sleep(60)

    def process_emails(self, last_reminder_date):
        expire_claims()
        platform = PlatformSettingMaster.get_settings()
        local_now = timezone.localtime(timezone.now(), timezone.get_default_timezone())
        if platform.expiry_reminder_enabled and local_now.time() >= time(12) and (last_reminder_date is None or (local_now - last_reminder_date).total_seconds() >= 300):
            try:
                call_command("send_plan_expiry_reminders", stdout=self.stdout, stderr=self.stderr)
            except CommandError as exc:
                self.stderr.write(str(exc))
            else:
                last_reminder_date = local_now

        if platform.welcome_email_enabled:
            self.send_welcome_emails(platform)

        if platform.hot_lead_confirmation_enabled:
            send_hot_lead_confirmations(platform)

        if platform.member_welcome_email_enabled:
            send_member_welcome_emails(platform)

        return last_reminder_date

    def send_welcome_emails(self, platform):
        pending = OrganisationMaster.objects.filter(is_active=True).exclude(pending_welcome_email="")
        for organisation in due_sources(pending, "organisation").order_by("pk")[:25]:
            recipient = organisation.pending_welcome_email
            subject, body = render_email(
                platform.welcome_email_subject,
                platform.welcome_email_body,
                organisation_name=organisation.name,
                organisation_id=organisation.organisation_id,
            )
            message = transactional_email(
                subject=subject,
                body=body,
                recipient=recipient,
                heading=f"Welcome to Minty, {organisation.name}",
                kind="organisation_welcome",
                detail_rows=(("Organisation ID", organisation.organisation_id),),
                action_label="Sign in to Minty",
            )

            def reconcile(status, attempts, completed_at):
                if status == State.ACCEPTED:
                    pending.filter(pk=organisation.pk, pending_welcome_email=recipient).update(
                        pending_welcome_email="",
                    )

            outcome = attempt_delivery(kind="organisation", source_id=organisation.pk, message=message,
                                       send=lambda messages: send_platform_mail(mailers, messages), reconcile=reconcile)
            if outcome is not None and outcome != State.ACCEPTED:
                self.stderr.write(f"Organisation {organisation.pk}: welcome mail state {outcome}.")
