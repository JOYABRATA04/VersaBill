from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from main.email_identity import check_organisation_email, normalize_login_email
from main.models import UserMaster


class Command(BaseCommand):
    help = "List unlinked workspace users or assign a confirmed sign-in email to an existing user."

    def add_arguments(self, parser):
        parser.add_argument("--list-unlinked", action="store_true")
        parser.add_argument("--user-id", type=int)
        parser.add_argument("--email")

    def handle(self, *args, **options):
        users = UserMaster.objects.filter(
            is_staff=False,
            is_superuser=False,
            organisation_memberships__isnull=False,
        )
        user_id = options["user_id"]
        address = options["email"]
        if options["list_unlinked"]:
            if user_id is not None or address is not None:
                raise CommandError("Use --list-unlinked on its own.")
            unlinked = users.filter(login_email__isnull=True).order_by("pk")
            for pk, username in unlinked.values_list("pk", "username").distinct().iterator():
                self.stdout.write(f"{pk}\t{username}")
            return

        email = normalize_login_email(address)
        if not user_id or not email:
            raise CommandError("Provide --user-id and a valid --email confirmed with the account holder.")

        try:
            with transaction.atomic():
                user = UserMaster.objects.select_for_update().filter(
                    pk=user_id, is_staff=False, is_superuser=False,
                ).first()
                if not user or not user.organisation_memberships.exists():
                    raise CommandError("No eligible workspace user has that ID.")
                if user.login_email and user.login_email != email:
                    raise CommandError("This user already has a different workspace sign-in email.")
                if not user.login_email:
                    owned = list(user.organisation_memberships.filter(role__code="owner")
                                 .values_list("organisation_id", flat=True)[:2])
                    if len(owned) > 1:
                        raise CommandError("Resolve multiple ownerships before linking this account.")
                    if owned:
                        try:
                            check_organisation_email(email, owned[0])
                        except ValidationError as exc:
                            raise CommandError(exc.messages[0]) from exc
                    user.login_email = email
                    user.save(update_fields=["login_email"])
        except IntegrityError as exc:
            raise CommandError("This email is already linked to another user.") from exc

        self.stdout.write(self.style.SUCCESS(f"Workspace sign-in email is linked for user {user_id}."))
