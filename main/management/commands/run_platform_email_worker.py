from datetime import time, timedelta
from functools import lru_cache
from math import ceil
from time import sleep

from django.core.checks import Tags
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.mail import mailers
from django.core.management import BaseCommand, CommandError, call_command
from django.db import close_old_connections, connections
from django.db.models import Exists
from django.utils import timezone

from main import live
from main.email_delivery import State, attempt_delivery, due_sources, expire_claims, send_platform_mail
from main.hot_lead_email import send_hot_lead_confirmations
from main.member_welcome_email import send_member_welcome_emails
from main.models import (
    EmailDelivery, HotLeadMaster, LicenseMaster, MemberWelcomeEmail, OrganisationMaster, PlatformSettingMaster,
)
from main.platform_email_templates import render_email
from main.transactional_email import transactional_email


RESCAN_SECONDS = 300


@lru_cache(maxsize=1)
def wake_client():
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
    return Redis.from_url(live.URL, socket_connect_timeout=1, socket_timeout=RESCAN_SECONDS + 5,
                          retry=Retry(NoBackoff(), 0), max_connections=1)


def wait_for_mail(seconds, stderr):
    if live.URL:
        try:
            wake_client().blpop(live.MAIL_WAKE, timeout=seconds)
            return
        except Exception as exc:
            stderr.write(f"Mail wake unavailable ({type(exc).__name__}). Using timed recovery.")
    sleep(min(seconds, 60))


def next_check(last_reminder, now):
    # BLPOP must not sleep past a future activation, retry or local noon.
    local = timezone.localtime(now, timezone.get_default_timezone())
    noon = local.replace(hour=12, minute=0, second=0, microsecond=0)
    deadline = now + timedelta(seconds=RESCAN_SECONDS)
    if local < noon:
        deadline = min(deadline, noon)
    elif last_reminder and last_reminder + timedelta(minutes=5) > local:
        deadline = min(deadline, last_reminder + timedelta(minutes=5))
    due = EmailDelivery.objects.filter(
        state=State.PENDING, available_at__gt=now, available_at__lt=deadline,
    ).order_by("available_at").values_list("available_at", flat=True).first()
    return max(1, ceil(((due or deadline) - now).total_seconds()))


class Command(BaseCommand):
    requires_system_checks = [Tags.models]
    help = "Send queued activation, organisation, member and contact emails, and run expiry reminders from noon."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process one cycle and exit.")

    def handle(self, *args, **options):
        last_reminder_date = None
        while True:
            delay = 60
            try:
                close_old_connections()
                started = timezone.now()
                last_reminder_date = self.process_emails(last_reminder_date)
                if not options["once"] and live.URL:
                    delay = 1 if self.more else next_check(last_reminder_date, started)
                    delay = max(1, delay - int((timezone.now() - started).total_seconds()))
            except Exception as exc:
                if options["once"]:
                    raise
                self.stderr.write(f"Platform email cycle failed ({type(exc).__name__}). Retrying in one minute.")
            finally:
                close_old_connections()

            if options["once"]:
                return
            # No idle MySQL connection during a blocking Redis wait.
            connections.close_all()
            wait_for_mail(delay, self.stderr)

    def process_emails(self, last_reminder_date):
        self.more = False
        now = timezone.now()
        # One read for an idle cycle. Keep the durable claim and source checks
        # in each sender, even if another process observed the same work.
        platform, created = PlatformSettingMaster.objects.annotate(
            expired_claims=Exists(EmailDelivery.objects.filter(state=State.SENDING, available_at__lte=now)),
            welcomes=Exists(OrganisationMaster.objects.filter(is_active=True, pending_welcome_email__gt="")),
            contacts=Exists(HotLeadMaster.objects.filter(confirmation_status=HotLeadMaster.ConfirmationStatus.PENDING)),
            invitations=Exists(MemberWelcomeEmail.objects.all()),
            activations=Exists(EmailDelivery.objects.filter(
                kind="plan_activation", state=State.PENDING, available_at__lte=now, generation="",
            )),
        ).get_or_create(pk=1)
        # An INSERT does not return annotations. Scan enabled queues on first use.
        if created or platform.expired_claims:
            expire_claims()
        local_now = timezone.localtime(now, timezone.get_default_timezone())
        if platform.expiry_reminder_enabled and local_now.time() >= time(12) and (last_reminder_date is None or (local_now - last_reminder_date).total_seconds() >= 300):
            try:
                call_command("send_plan_expiry_reminders", stdout=self.stdout, stderr=self.stderr)
            except CommandError as exc:
                self.stderr.write(str(exc))
            else:
                last_reminder_date = local_now

        if platform.welcome_email_enabled and (created or platform.welcomes):
            self.send_welcome_emails(platform)

        if platform.hot_lead_confirmation_enabled and (created or platform.contacts):
            self.more |= send_hot_lead_confirmations(platform)

        if platform.member_welcome_email_enabled and (created or platform.invitations):
            self.more |= send_member_welcome_emails(platform)

        if platform.activation_email_enabled and (created or platform.activations):
            self.send_activations(platform)

        return last_reminder_date

    def send_welcome_emails(self, platform):
        pending = OrganisationMaster.objects.filter(is_active=True, pending_welcome_email__gt="")
        batch = list(due_sources(pending, "organisation").only(
            "name", "organisation_id", "pending_welcome_email",
        ).order_by("pk")[:25])
        if len(batch) == 25:
            self.more = True
        for organisation in batch:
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

    def send_activations(self, platform):
        now = timezone.now()
        pending = EmailDelivery.objects.filter(
            kind="plan_activation", state=State.PENDING, available_at__lte=now, generation="",
        )
        ids = list(pending.order_by("available_at", "pk").values_list("source_id", flat=True)[:25])
        if len(ids) == 25:
            self.more = True
        if not ids:
            return
        grants = LicenseMaster.objects.filter(source="payment").select_related(
            "subscription__organisation",
        ).defer("payment_reference", "confirmed_by", "subscription__organisation__address").in_bulk(ids)
        for pk in ids:
            grant = grants.get(pk)
            if not grant or not grant.is_valid or not grant.subscription.organisation.is_active:
                pending.filter(source_id=pk).update(state=State.FAILED, last_error="InactiveLicense", updated_at=now)
                continue
            org = grant.subscription.organisation
            recipient = org.email.strip()
            try:
                validate_email(recipient)
            except ValidationError:
                pending.filter(source_id=pk).update(state=State.FAILED, last_error="MissingOrganisationEmail", updated_at=now)
                continue
            start = timezone.localtime(grant.subscription.starts_at).strftime("%d %b %Y, %I:%M %p %Z")
            end = timezone.localtime(grant.expires_at).strftime("%d %b %Y, %I:%M %p %Z")
            amount = f"₹{grant.amount_paid:,.2f}"
            subject, body = render_email(
                platform.activation_email_subject, platform.activation_email_body,
                organisation_name=org.name, organisation_id=org.organisation_id, plan_name=grant.plan_name,
                start_date=start, expiry_date=end, amount_paid=amount,
            )
            features = ", ".join(str(grant._meta.get_field(k).verbose_name) for k in grant.FEATURES if getattr(grant, k))
            message = transactional_email(
                subject=subject, body=body, recipient=recipient, kind="plan_activation",
                heading=f"Your {grant.plan_name} plan is active", action_label="Open Minty",
                detail_rows=(
                    ("Organisation", org.name), ("Organisation ID", org.organisation_id),
                    ("Plan", grant.plan_name), ("Amount paid", amount), ("Starts", start), ("Ends", end),
                    ("Active outlets", grant.max_outlets or "Unlimited"),
                    ("Daily users", grant.daily_users or "Unlimited"),
                    ("Daily orders", grant.daily_orders or "Unlimited"),
                    ("Included", "POS" + (", " + features if features else "")),
                ),
            )
            attempt_delivery(kind="plan_activation", source_id=pk, message=message,
                             send=lambda messages: send_platform_mail(mailers, messages),
                             reconcile=lambda *_: None)
