from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.core.mail import mailers
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.utils import timezone

from main.models import OrganisationMembershipMaster, PlatformSettingMaster, SubscriptionMaster
from main.platform_email_templates import render_email
from main.transactional_email import transactional_email


def reminder_recipient(subscription):
    for candidate in (subscription.organisation.email, subscription.owner_login_email):
        address = (candidate or "").strip()
        try:
            validate_email(address)
        except ValidationError:
            continue
        return address
    return None

class Command(BaseCommand):
    help = "Email organisations whose current plan ends three local calendar days from today."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count reminders without sending email.")

    def handle(self, *args, **options):
        platform = PlatformSettingMaster.get_settings()
        if not platform.expiry_reminder_enabled:
            self.stdout.write("Plan expiry reminders are disabled.")
            return

        now = timezone.now()
        local_tz = timezone.get_default_timezone()
        target_date = timezone.localdate(now, local_tz) + timedelta(days=3)
        start = datetime.combine(target_date, time.min, tzinfo=local_tz)
        end = start + timedelta(days=1)

        current = SubscriptionMaster.objects.filter(
            organisation_id=OuterRef("organisation_id"),
            status__in=[SubscriptionMaster.STATUS_TRIAL, SubscriptionMaster.STATUS_ACTIVE],
            starts_at__lte=now,
            ends_at__gt=now,
        ).order_by("-created_at", "-pk")
        eligible = SubscriptionMaster.objects.filter(
            pk=Subquery(current.values("pk")[:1]),
            organisation__is_active=True,
            ends_at__gte=start,
            ends_at__lt=end,
        ).exclude(expiry_reminder_for=F("ends_at"))

        owner_email = OrganisationMembershipMaster.objects.filter(
            organisation_id=OuterRef("organisation_id"),
            is_active=True,
            role__code=OrganisationMembershipMaster.ROLE_OWNER,
            role__organisation_id=F("organisation_id"),
            user__is_active=True,
            user__is_staff=False,
            user__is_superuser=False,
            user__login_email__isnull=False,
        ).exclude(user__login_email="").order_by("joined_at", "pk").values("user__login_email")
        eligible = eligible.annotate(owner_login_email=Subquery(owner_email[:1]))

        if options["dry_run"]:
            candidates = eligible.filter(
                ~Q(organisation__email="") | Q(owner_login_email__isnull=False),
            ).count()
            self.stdout.write(f"{target_date}: {candidates} candidate reminders.")
            return

        sent = failed = skipped = 0
        for pk in eligible.order_by("pk").values_list("pk", flat=True).iterator():
            with transaction.atomic():
                # Lock the subscription before checking again so another
                # worker cannot also send a reminder for this expiry.
                locked = SubscriptionMaster.objects.select_for_update().filter(pk=pk).first()
                if locked is None or locked.expiry_reminder_for == locked.ends_at:
                    skipped += 1
                    continue
                subscription = eligible.select_related("organisation", "plan").filter(pk=pk).first()
                if subscription is None:
                    skipped += 1
                    continue
                address = reminder_recipient(subscription)
                if not address:
                    self.stderr.write(f"Subscription {pk}: no valid business or owner email.")
                    skipped += 1
                    continue

                plan_name = subscription.plan.name if subscription.plan else (
                    "Minty trial" if subscription.status == SubscriptionMaster.STATUS_TRIAL else "Minty plan"
                )
                expiry = timezone.localtime(subscription.ends_at, local_tz).strftime("%d %B %Y at %I:%M %p %Z")
                subject, body = render_email(
                    platform.expiry_reminder_subject,
                    platform.expiry_reminder_body,
                    organisation_name=subscription.organisation.name,
                    organisation_id=subscription.organisation.organisation_id,
                    plan_name=plan_name,
                    expiry_date=expiry,
                )
                try:
                    message = transactional_email(
                        subject=subject,
                        body=body,
                        recipient=address,
                        heading="Your Minty plan is ending soon",
                        kind="plan_expiry",
                        detail_rows=(("Expires on", expiry), ("Current plan", plan_name)),
                        action_label="Sign in to Minty",
                    )
                    delivered = mailers.default.send_messages([message])
                except Exception as exc:
                    self.stderr.write(f"Subscription {pk}: email failed ({type(exc).__name__}).")
                    delivered = 0
                if delivered != 1:
                    failed += 1
                    continue

                subscription.expiry_reminder_for = subscription.ends_at
                subscription.save(update_fields=["expiry_reminder_for"])
                sent += 1

        self.stdout.write(f"{target_date}: sent {sent}, skipped {skipped}, failed {failed}.")
        if failed:
            raise CommandError("Some reminders failed. Rerun this command today to retry them.")
