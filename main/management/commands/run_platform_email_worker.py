from datetime import time, timedelta
from functools import lru_cache
from math import ceil
from time import sleep

from django.core.checks import Tags
from django.core.exceptions import ValidationError
from django.core.mail import mailers
from django.core.management import BaseCommand
from django.core.validators import validate_email
from django.db import close_old_connections, connections
from django.db.models import Exists, Q
from django.utils import timezone

from main import live
from main.email_delivery import State, attempt_delivery, due_sources, expire_claims, send_platform_mail
from main.hot_lead_email import send_hot_lead_confirmations
from main.member_welcome_email import send_member_welcome_emails
from main.models import (
    EmailDelivery,
    HotLeadMaster,
    LicenseMaster,
    MemberWelcomeEmail,
    OrganisationMaster,
    PlatformSettingMaster,
    SubscriptionMaster,
)
from main.platform_email_templates import render_email
from main.management.commands.send_plan_expiry_reminders import (
    expired_subscriptions_queryset,
    send_due_subscription_expiries,
    send_due_subscription_reminders,
)
from main.transactional_email import transactional_email


# Adaptive polling bounds:
# - With Redis wake (BLPOP), idle safety-net checks back off up to 30 min.
# - Without Redis, idle checks back off from 30s up to 5 min.
RESCAN_SECONDS = 300
REDIS_MAX_IDLE_SECONDS = 1800
NO_REDIS_BASE_SECONDS = 30
NO_REDIS_MAX_IDLE_SECONDS = 300
EXPIRED_SKIP_COOLDOWN = timedelta(minutes=30)


@lru_cache(maxsize=1)
def wake_client():
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
    return Redis.from_url(live.URL, socket_connect_timeout=1, socket_timeout=REDIS_MAX_IDLE_SECONDS + 5,
                          retry=Retry(NoBackoff(), 0), max_connections=1)


def wait_for_mail(seconds, stderr):
    if live.URL:
        try:
            wake_client().blpop(live.MAIL_WAKE, timeout=seconds)
            return True
        except Exception as exc:
            stderr.write(f"Mail wake unavailable ({type(exc).__name__}). Using timed recovery.")
            sleep(min(seconds, 60))
            return False
    sleep(seconds)
    return True


def adaptive_idle_seconds(idle_cycles, *, has_redis):
    if idle_cycles <= 0:
        return RESCAN_SECONDS if has_redis else NO_REDIS_BASE_SECONDS
    if has_redis:
        return min(RESCAN_SECONDS * (2 ** min(idle_cycles - 1, 3)), REDIS_MAX_IDLE_SECONDS)
    return min(NO_REDIS_BASE_SECONDS * (2 ** min(idle_cycles - 1, 4)), NO_REDIS_MAX_IDLE_SECONDS)


def next_check(last_reminder, now, *, max_seconds=RESCAN_SECONDS, check_reminders=True, check_expired=True):
    # BLPOP and adaptive sleep must never overshoot a scheduled activation,
    # retry deadline, claim-lease expiry, local noon, or upcoming plan expiry.
    local = timezone.localtime(now, timezone.get_default_timezone())
    noon = local.replace(hour=12, minute=0, second=0, microsecond=0)
    deadline = now + timedelta(seconds=max_seconds)
    if check_reminders:
        if local < noon:
            deadline = min(deadline, noon)
        elif last_reminder and timezone.localdate(last_reminder) < local.date():
            deadline = min(deadline, noon)
    due = (
        EmailDelivery.objects.filter(
            Q(state=State.PENDING) | Q(state=State.SENDING),
            available_at__gt=now,
            available_at__lt=deadline,
        )
        .order_by("available_at")
        .values_list("available_at", flat=True)
        .first()
    )
    if due:
        deadline = min(deadline, due)
    if check_expired:
        expiring_soon = (
            SubscriptionMaster.objects.filter(
                organisation__is_active=True,
                status__in=(SubscriptionMaster.STATUS_TRIAL, SubscriptionMaster.STATUS_ACTIVE),
                ends_at__gt=now,
                ends_at__lt=deadline,
            )
            .order_by("ends_at")
            .values_list("ends_at", flat=True)
            .first()
        )
        if expiring_soon:
            deadline = min(deadline, expiring_soon)
    return max(1, ceil((deadline - now).total_seconds()))


class Command(BaseCommand):
    requires_system_checks = [Tags.models]
    help = "Send queued activation, organisation, member, contact, reminder, and subscription-expired emails."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process one cycle and exit.")

    def _reset_state(self):
        self.more = False
        self.did_work = False
        self.reminders_enabled = True
        self.expired_enabled = True

    def handle(self, *args, **options):
        last_reminder_date = None
        idle_cycles = 0
        self._last_settings_updated_at = None
        self._expired_cooldown_until = None
        while True:
            has_redis = bool(live.URL)
            delay = NO_REDIS_BASE_SECONDS
            try:
                close_old_connections()
                started = timezone.now()
                last_reminder_date = self.process_emails(last_reminder_date)
                if options["once"]:
                    return
                if self.more:
                    idle_cycles = 0
                    delay = 1
                elif self.did_work:
                    idle_cycles = 0
                    backoff = adaptive_idle_seconds(0, has_redis=has_redis)
                    delay = next_check(
                        last_reminder_date,
                        timezone.now(),
                        max_seconds=backoff,
                        check_reminders=self.reminders_enabled,
                        check_expired=self.expired_enabled,
                    )
                else:
                    idle_cycles += 1
                    backoff = adaptive_idle_seconds(idle_cycles, has_redis=has_redis)
                    delay = next_check(
                        last_reminder_date,
                        timezone.now(),
                        max_seconds=backoff,
                        check_reminders=self.reminders_enabled,
                        check_expired=self.expired_enabled,
                    )
                delay = max(1, delay - int((timezone.now() - started).total_seconds()))
            except Exception:
                if options["once"]:
                    raise
                idle_cycles += 1
                delay = adaptive_idle_seconds(idle_cycles, has_redis=False)
                self.stderr.write(f"Platform email cycle failed. Retrying in {delay}s.")
            finally:
                close_old_connections()

            if options["once"]:
                return
            # No idle MySQL connection during a blocking Redis wait or sleep.
            connections.close_all()
            redis_ok = wait_for_mail(delay, self.stderr)
            if not redis_ok:
                idle_cycles = min(idle_cycles, 1)

    def process_emails(self, last_reminder_date):
        self._reset_state()
        now = timezone.now()
        # One read for an idle cycle. Durable claims and source checks remain
        # inside each sender to prevent duplicate delivery across workers.
        platform, created = PlatformSettingMaster.objects.annotate(
            expired_claims=Exists(EmailDelivery.objects.filter(state=State.SENDING, available_at__lte=now)),
            welcomes=Exists(OrganisationMaster.objects.filter(is_active=True, pending_welcome_email__gt="")),
            contacts=Exists(HotLeadMaster.objects.filter(confirmation_status=HotLeadMaster.ConfirmationStatus.PENDING)),
            invitations=Exists(MemberWelcomeEmail.objects.all()),
            activations=Exists(EmailDelivery.objects.filter(
                kind="plan_activation", state=State.PENDING, available_at__lte=now, generation="",
            )),
            expired_due=Exists(expired_subscriptions_queryset(now, include_blocked=False)),
        ).get_or_create(pk=1)

        # Reset daily/cooldown caches if an admin changed platform email settings.
        last_settings_updated_at = getattr(self, "_last_settings_updated_at", None)
        if last_settings_updated_at is not None and platform.updated_at != last_settings_updated_at:
            last_reminder_date = None
            self._expired_cooldown_until = None
        self._last_settings_updated_at = platform.updated_at

        self.reminders_enabled = platform.expiry_reminder_enabled
        self.expired_enabled = getattr(platform, "subscription_expired_email_enabled", True)

        if created or platform.expired_claims:
            self.did_work = True
            expire_claims()

        local_now = timezone.localtime(now, timezone.get_default_timezone())
        today = local_now.date()
        last_date = timezone.localdate(last_reminder_date, timezone.get_default_timezone()) if last_reminder_date else None
        if platform.expiry_reminder_enabled and local_now.time() >= time(12) and last_date != today:
            stats = send_due_subscription_reminders(
                platform,
                now=now,
                stdout=self.stdout,
                stderr=self.stderr,
            )
            if stats["sent"] or stats["failed"]:
                self.did_work = True
            if stats["more"]:
                self.more = True
            elif not stats["retry_pending"]:
                # Mark today's reminder sweep complete so we don't re-scan
                # SubscriptionMaster every wake cycle until tomorrow's noon.
                last_reminder_date = local_now

        cooldown_until = getattr(self, "_expired_cooldown_until", None)
        if (
            self.expired_enabled
            and (created or platform.expired_due)
            and (cooldown_until is None or now >= cooldown_until)
        ):
            stats = send_due_subscription_expiries(
                platform,
                now=now,
                stdout=self.stdout,
                stderr=self.stderr,
            )
            if stats["sent"] or stats["failed"]:
                self.did_work = True
            if stats["more"]:
                self.more = True
            elif stats["skipped"] and not stats["sent"] and not stats["retry_pending"]:
                # Avoid repeatedly re-scanning orgs missing an email address.
                self._expired_cooldown_until = now + EXPIRED_SKIP_COOLDOWN
            else:
                self._expired_cooldown_until = None

        if platform.welcome_email_enabled and (created or platform.welcomes):
            self.did_work = True
            self.send_welcome_emails(platform)

        if platform.hot_lead_confirmation_enabled and (created or platform.contacts):
            self.did_work = True
            self.more |= send_hot_lead_confirmations(platform)

        if platform.member_welcome_email_enabled and (created or platform.invitations):
            self.did_work = True
            self.more |= send_member_welcome_emails(platform)

        if platform.activation_email_enabled and (created or platform.activations):
            self.did_work = True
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

            def reconcile(status, attempts, completed_at, *, _org_pk=organisation.pk, _recipient=recipient):
                if status == State.ACCEPTED:
                    pending.filter(pk=_org_pk, pending_welcome_email=_recipient).update(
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
