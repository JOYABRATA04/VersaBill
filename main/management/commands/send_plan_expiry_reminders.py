"""Subscription expiry reminder (days 3..0) and post-expiry notification sender & command."""
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.core.mail import mailers
from django.core.management.base import BaseCommand
from django.core.validators import validate_email
from django.db.models import Exists, F, OuterRef, Subquery
from django.utils import timezone

from main.email_delivery import State, attempt_delivery, send_platform_mail
from main.models import (
    EmailDelivery,
    OrganisationMembershipMaster,
    PlatformSettingMaster,
    SubscriptionMaster,
)
from main.platform_email_templates import render_email
from main.transactional_email import transactional_email


REMINDER_DAYS = 3
EXPIRED_LOOKBACK_DAYS = 7
BATCH_LIMIT = 25
SCAN_CHUNK = 50

EXPIRY_KIND = "expiry"
EXPIRED_KIND = "plan_expired"
ACTIVE_STATUSES = (SubscriptionMaster.STATUS_TRIAL, SubscriptionMaster.STATUS_ACTIVE)
EXPIRED_STATUSES = (*ACTIVE_STATUSES, SubscriptionMaster.STATUS_EXPIRED)


def reminder_timeframe(days_left):
    if days_left <= 0:
        return "expires today"
    if days_left == 1:
        return "expires tomorrow"
    return f"expires in {days_left} days"


def plan_label(subscription):
    if subscription.plan_id and subscription.plan:
        return subscription.plan.name
    if subscription.status == SubscriptionMaster.STATUS_TRIAL:
        return "Minty trial"
    return "Minty plan"


def reminder_recipient(subscription):
    for candidate in (subscription.organisation.email, getattr(subscription, "owner_login_email", "")):
        address = (candidate or "").strip()
        try:
            validate_email(address)
        except ValidationError:
            continue
        return address
    return None


def _owner_email_subquery():
    return (
        OrganisationMembershipMaster.objects.filter(
            organisation_id=OuterRef("organisation_id"),
            is_active=True,
            role__code=OrganisationMembershipMaster.ROLE_OWNER,
            role__organisation_id=F("organisation_id"),
            user__is_active=True,
            user__is_staff=False,
            user__is_superuser=False,
            user__login_email__isnull=False,
        )
        .exclude(user__login_email="")
        .order_by("joined_at", "pk")
        .values("user__login_email")[:1]
    )


def _active_renewal_exists(now):
    return SubscriptionMaster.objects.filter(
        organisation_id=OuterRef("organisation_id"),
        status__in=ACTIVE_STATUSES,
        starts_at__gt=now,
        starts_at__lte=OuterRef("ends_at"),
        ends_at__gt=OuterRef("ends_at"),
    )


def reminder_generation(ends_at, days_left):
    return f"{ends_at.isoformat()}|d{days_left}"


def _legacy_reminder_sent(subscription, days_left, delivery_rows):
    if days_left != REMINDER_DAYS:
        return False
    if subscription.expiry_reminder_for == subscription.ends_at:
        return True
    return (subscription.pk, subscription.ends_at.isoformat()) in delivery_rows


def _reminder_candidates(now, local_tz):
    today = timezone.localdate(now, local_tz)
    window_start = datetime.combine(today, time.min, tzinfo=local_tz)
    window_end = datetime.combine(today + timedelta(days=REMINDER_DAYS + 1), time.min, tzinfo=local_tz)

    current = SubscriptionMaster.objects.filter(
        organisation_id=OuterRef("organisation_id"),
        status__in=ACTIVE_STATUSES,
        starts_at__lte=now,
        ends_at__gt=now,
    ).order_by("-created_at", "-pk")

    return (
        SubscriptionMaster.objects.filter(
            pk=Subquery(current.values("pk")[:1]),
            organisation__is_active=True,
            ends_at__gt=now,
            ends_at__gte=window_start,
            ends_at__lt=window_end,
        )
        .filter(~Exists(_active_renewal_exists(now)))
        .annotate(owner_login_email=Subquery(_owner_email_subquery()))
        .select_related("organisation", "plan")
        .only(
            "status",
            "ends_at",
            "expiry_reminder_for",
            "organisation__name",
            "organisation__organisation_id",
            "organisation__email",
            "plan__name",
        )
        .order_by("pk")
    )


def _fetch_delivery_states(kind, source_ids, generations):
    if not source_ids or not generations:
        return {}
    rows = EmailDelivery.objects.filter(
        kind=kind,
        source_id__in=source_ids,
        generation__in=generations,
    ).values_list("source_id", "generation", "state", "available_at")
    return {(sid, gen): (state, available_at) for sid, gen, state, available_at in rows}


def _is_blocked(delivery_info, now):
    if delivery_info is None:
        return False
    state, available_at = delivery_info
    return not (state == State.PENDING and available_at <= now)


def _send_platform_messages(messages):
    return send_platform_mail(mailers, messages)


def send_due_subscription_reminders(platform, *, dry_run=False, now=None, stdout=None, stderr=None):
    """Send daily expiry reminders for both trial and paid plans from day 3 through day 0."""
    stats = {"sent": 0, "skipped": 0, "failed": 0, "candidates": 0, "more": False, "retry_pending": False}
    if not platform.expiry_reminder_enabled:
        if stdout:
            stdout.write("Plan expiry reminders are disabled.")
        return stats

    now = now or timezone.now()
    local_tz = timezone.get_default_timezone()
    today = timezone.localdate(now, local_tz)
    eligible = _reminder_candidates(now, local_tz)

    after = 0
    while True:
        chunk = list(eligible.filter(pk__gt=after)[:SCAN_CHUNK])
        if not chunk:
            break
        after = chunk[-1].pk

        source_ids = [sub.pk for sub in chunk]
        generations = set()
        per_sub = []
        for sub in chunk:
            expiry_date = timezone.localtime(sub.ends_at, local_tz).date()
            days_left = (expiry_date - today).days
            if not (0 <= days_left <= REMINDER_DAYS):
                continue
            gen = reminder_generation(sub.ends_at, days_left)
            generations.add(gen)
            if days_left == REMINDER_DAYS:
                generations.add(sub.ends_at.isoformat())
            per_sub.append((sub, days_left, gen))

        deliveries = _fetch_delivery_states(EXPIRY_KIND, source_ids, generations)
        for sub, days_left, gen in per_sub:
            if _legacy_reminder_sent(sub, days_left, deliveries):
                continue
            info = deliveries.get((sub.pk, gen))
            if _is_blocked(info, now):
                if info and info[0] == State.PENDING and info[1] > now:
                    stats["retry_pending"] = True
                continue

            address = reminder_recipient(sub)
            if dry_run:
                if address:
                    stats["candidates"] += 1
                continue

            if not address:
                stats["skipped"] += 1
                continue

            name = plan_label(sub)
            expiry = timezone.localtime(sub.ends_at, local_tz).strftime("%d %B %Y at %I:%M %p %Z")
            timeframe = reminder_timeframe(days_left)
            subject, body = render_email(
                platform.expiry_reminder_subject,
                platform.expiry_reminder_body,
                organisation_name=sub.organisation.name,
                organisation_id=sub.organisation.organisation_id,
                plan_name=name,
                expiry_date=expiry,
                expiry_timeframe=timeframe,
                days_left=str(days_left),
            )
            heading = (
                "Your Minty plan expires today"
                if days_left == 0
                else (
                    "Your Minty plan expires tomorrow"
                    if days_left == 1
                    else f"Your Minty plan expires in {days_left} days"
                )
            )
            message = transactional_email(
                subject=subject,
                body=body,
                recipient=address,
                heading=heading,
                kind="plan_expiry",
                detail_rows=(
                    ("Expires on", expiry),
                    ("Current plan", name),
                    ("Time remaining", "Last day" if days_left == 0 else f"{days_left} day{'s' if days_left != 1 else ''}"),
                ),
                action_label="Sign in to Minty",
            )

            def reconcile(status, attempts, completed_at, *, _sub=sub, _days_left=days_left):
                if status == State.ACCEPTED and _days_left == 0:
                    SubscriptionMaster.objects.filter(pk=_sub.pk, ends_at=_sub.ends_at).update(
                        expiry_reminder_for=_sub.ends_at,
                    )

            status = attempt_delivery(
                kind=EXPIRY_KIND,
                source_id=sub.pk,
                generation=gen,
                message=message,
                send=_send_platform_messages,
                reconcile=reconcile,
            )
            if status == State.ACCEPTED:
                stats["sent"] += 1
            elif status is not None:
                stats["failed"] += 1
                if status == State.PENDING:
                    stats["retry_pending"] = True
            if stats["sent"] + stats["failed"] >= BATCH_LIMIT:
                stats["more"] = True
                break

        if stats["more"] or len(chunk) < SCAN_CHUNK:
            break

    if stdout:
        if dry_run:
            stdout.write(f"{today}: {stats['candidates']} candidate reminders.")
        else:
            stdout.write(
                f"{today}: sent {stats['sent']}, skipped {stats['skipped']}, incomplete {stats['failed']}."
            )
    return stats


def expired_subscriptions_queryset(now=None, *, include_blocked=True):
    """Latest recently expired trial or paid subscription for active orgs with no valid plan."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=EXPIRED_LOOKBACK_DAYS)

    valid_current = SubscriptionMaster.objects.filter(
        organisation_id=OuterRef("organisation_id"),
        status__in=ACTIVE_STATUSES,
        starts_at__lte=now,
        ends_at__gt=now,
    )
    latest_expired = SubscriptionMaster.objects.filter(
        organisation_id=OuterRef("organisation_id"),
        status__in=EXPIRED_STATUSES,
        ends_at__lte=now,
        ends_at__gte=cutoff,
    ).order_by("-ends_at", "-pk")

    qs = SubscriptionMaster.objects.filter(
        pk=Subquery(latest_expired.values("pk")[:1]),
        organisation__is_active=True,
        ends_at__lte=now,
        ends_at__gte=cutoff,
    ).filter(~Exists(valid_current))

    if not include_blocked:
        blocked = EmailDelivery.objects.filter(
            kind=EXPIRED_KIND,
            source_id=OuterRef("pk"),
        ).exclude(state=State.PENDING, available_at__lte=now)
        qs = qs.filter(~Exists(blocked))
    return qs


def send_due_subscription_expiries(platform, *, dry_run=False, now=None, stdout=None, stderr=None):
    """Send a single professional subscription-expired email after a trial or paid plan expires."""
    stats = {"sent": 0, "skipped": 0, "failed": 0, "candidates": 0, "more": False, "retry_pending": False}
    if not getattr(platform, "subscription_expired_email_enabled", True):
        return stats

    now = now or timezone.now()
    local_tz = timezone.get_default_timezone()
    eligible = (
        expired_subscriptions_queryset(now, include_blocked=False)
        .annotate(owner_login_email=Subquery(_owner_email_subquery()))
        .select_related("organisation", "plan")
        .only(
            "status",
            "ends_at",
            "organisation__name",
            "organisation__organisation_id",
            "organisation__email",
            "plan__name",
        )
        .order_by("pk")
    )

    after = 0
    while True:
        chunk = list(eligible.filter(pk__gt=after)[:SCAN_CHUNK])
        if not chunk:
            break
        after = chunk[-1].pk

        source_ids = [sub.pk for sub in chunk]
        generations = {sub.ends_at.isoformat() for sub in chunk}
        deliveries = _fetch_delivery_states(EXPIRED_KIND, source_ids, generations)

        for sub in chunk:
            gen = sub.ends_at.isoformat()
            info = deliveries.get((sub.pk, gen))
            if _is_blocked(info, now):
                if info and info[0] == State.PENDING and info[1] > now:
                    stats["retry_pending"] = True
                continue

            address = reminder_recipient(sub)
            if dry_run:
                if address:
                    stats["candidates"] += 1
                continue

            if not address:
                stats["skipped"] += 1
                continue

            name = plan_label(sub)
            expired_on = timezone.localtime(sub.ends_at, local_tz).strftime("%d %B %Y at %I:%M %p %Z")
            subject, body = render_email(
                platform.subscription_expired_email_subject,
                platform.subscription_expired_email_body,
                organisation_name=sub.organisation.name,
                organisation_id=sub.organisation.organisation_id,
                plan_name=name,
                expiry_date=expired_on,
            )
            message = transactional_email(
                subject=subject,
                body=body,
                recipient=address,
                heading="Your Minty subscription has expired",
                kind="plan_expired",
                detail_rows=(
                    ("Expired on", expired_on),
                    ("Previous plan", name),
                    ("Organisation ID", sub.organisation.organisation_id),
                ),
                action_label="Sign in to Minty",
            )
            status = attempt_delivery(
                kind=EXPIRED_KIND,
                source_id=sub.pk,
                generation=gen,
                message=message,
                send=_send_platform_messages,
                reconcile=lambda *_: None,
            )
            if status == State.ACCEPTED:
                stats["sent"] += 1
            elif status is not None:
                stats["failed"] += 1
                if status == State.PENDING:
                    stats["retry_pending"] = True
            if stats["sent"] + stats["failed"] >= BATCH_LIMIT:
                stats["more"] = True
                break

        if stats["more"] or len(chunk) < SCAN_CHUNK:
            break

    if stdout and (dry_run or stats["sent"] or stats["failed"] or stats["skipped"]):
        today = timezone.localdate(now, local_tz)
        if dry_run:
            stdout.write(f"{today}: {stats['candidates']} candidate expired notices.")
        else:
            stdout.write(
                f"{today}: expired notices sent {stats['sent']}, skipped {stats['skipped']}, incomplete {stats['failed']}."
            )
    return stats


class Command(BaseCommand):
    help = "Email organisations for expiring plans (days 3 through last day) and recently expired plans."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count emails without sending.")
        parser.add_argument(
            "--include-expired",
            action="store_true",
            help="Also check and send post-expiry notices for recently expired subscriptions.",
        )

    def handle(self, *args, **options):
        platform = PlatformSettingMaster.get_settings()
        send_due_subscription_reminders(
            platform,
            dry_run=options["dry_run"],
            stdout=self.stdout,
            stderr=self.stderr,
        )
        if options["include_expired"]:
            send_due_subscription_expiries(
                platform,
                dry_run=options["dry_run"],
                stdout=self.stdout,
                stderr=self.stderr,
            )
