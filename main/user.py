import json
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import F, Exists, OuterRef
from django.http import JsonResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_POST
from django.http import HttpResponseForbidden
from django.contrib.auth import login, logout
from django.shortcuts import render, redirect
from django.utils import timezone
from .audit import record_audit
from .email_identity import get_or_create_email_user, normalize_login_email
from .access_control import get_active_membership, get_active_outlet

from .models import (
    UserMaster,
    PermissionMaster,
    OutletMaster,
    RoleMaster,
    OrganisationMembershipMaster,
    UserOutletAssignmentMaster,
    MemberWelcomeEmail,
    PlatformSettingMaster,
)

# ---------------------------------------------------------
# GENERAL HELPERS
# ---------------------------------------------------------

def _json_body(request):
    """Safely parse a JSON request body."""

    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}

    return data if isinstance(data, dict) else {}

def _json_error(message, status=400):
    return JsonResponse(
        {
            "ok": False,
            "error": message,
        },
        status=status,
    )


# ---------------------------------------------------------
# USER MANAGEMENT
# ---------------------------------------------------------

def _get_users_membership(request):
    """Return the authenticated user's active organisation membership."""
    return getattr(request, "workspace_membership", None) or get_active_membership(request)


def _get_users_current_outlet(request, membership):
    """
    Return the currently selected active outlet in this organisation.
    The workspace should normally have selected it already.
    """
    return getattr(request, "workspace_outlet", None) or get_active_outlet(request, membership)


def _users_allowed_outlets(membership, selected_outlet=None):
    """
    Owner can assign members to any active outlet.
    Admin, Manager and other permitted users work only with
    the currently selected outlet on this page.
    """
    if membership.role.code == "owner":
        return OutletMaster.objects.filter(
            organisation_id=membership.organisation_id,
            is_active=True,
        ).order_by("name")

    if not selected_outlet:
        return OutletMaster.objects.none()

    return OutletMaster.objects.filter(
        pk=selected_outlet.pk,
        organisation_id=membership.organisation_id,
        is_active=True,
    )


def _can_manage_users(membership):
    if membership.role.code in ("owner", "admin"):
        return True

    return membership.role.permissions.filter(
        code="staff.manage"
    ).exists()


def _can_assign_role(actor, role):
    if role.organisation_id != actor.organisation_id or role.code in {"owner", "admin"}:
        return False
    if actor.role.code in {"owner", "admin"}:
        return True
    actor_codes = set(actor.role.permissions.values_list("code", flat=True))
    target_codes = {permission.code for permission in role.permissions.all()}
    return role.code != "manager" and "staff.manage" not in target_codes and target_codes <= actor_codes


def users_page(request):
    """Display team members assigned to the currently selected outlet."""
    if not request.user.is_authenticated:
        return redirect("main:auth")

    membership = _get_users_membership(request)

    if not membership:
        logout(request)
        return redirect("main:auth")

    if not _can_manage_users(membership):
        return HttpResponseForbidden(
            "You do not have permission to manage team members."
        )

    selected_outlet = _get_users_current_outlet(request, membership)

    if not selected_outlet:
        return HttpResponseForbidden(
            "No active outlet is selected."
        )

    is_owner = membership.role.code == "owner"
    is_owner_admin = membership.role.code in ("owner", "admin")

    # Ensure older organisations have a Manager system role.
    if is_owner_admin:
        manager_role, created = RoleMaster.objects.get_or_create(
            organisation=membership.organisation,
            code="manager",
            defaults={
                "name": "Manager",
                "is_system": True,
            },
        )

        if created:
            manager_permission_codes = [
                "dashboard.view",
                "pos.use",
                "orders.view",
                "orders.manage",
                "products.view",
                "customers.view",
                "customers.manage",
                "reports.view",
                "staff.manage",
            ]

            manager_permissions = PermissionMaster.objects.filter(
                code__in=manager_permission_codes
            )

            manager_role.permissions.set(manager_permissions)

    outlets = _users_allowed_outlets(
        membership,
        selected_outlet,
    )

    roles = (
        RoleMaster.objects.filter(
            organisation=membership.organisation,
        )
        .exclude(code__in=["owner", "admin"])
        .prefetch_related("permissions")
        .order_by("name")
    )

    roles = [role for role in roles if _can_assign_role(membership, role)]

    # Check whether each member has an active assignment in this outlet.
    active_assignment = UserOutletAssignmentMaster.objects.filter(
        membership_id=OuterRef("pk"),
        outlet=selected_outlet,
        is_active=True,
    )

    team_members = (
        OrganisationMembershipMaster.objects.filter(
            organisation=membership.organisation,
            role__organisation_id=F("organisation_id"),
            outlet_assignments__outlet=selected_outlet,
        )
        .annotate(
            outlet_access_active=Exists(active_assignment)
        )
        .select_related("user", "role")
        .prefetch_related("outlet_assignments__outlet")
        .distinct()
        .order_by("-joined_at")
    )

    total_members = team_members.count()

    active_members = team_members.filter(
        is_active=True,
        user__is_active=True,
        outlet_access_active=True,
    ).count()

    manageable_member_ids = {
        member.pk
        for member in team_members
        if _can_manage_target_member(
            membership,
            member,
            selected_outlet,
        )
    }

    context = {
        "page_name": "users",
        "team_members": team_members,
        "outlets": outlets,
        "selected_outlet": selected_outlet,
        "assignable_roles": roles,
        "total_members": total_members,
        "active_members": active_members,
        "inactive_members": total_members - active_members,
        "roles_count": RoleMaster.objects.filter(
            organisation=membership.organisation
        ).count(),
        "can_assign_manager": is_owner_admin,
        "is_organisation_owner": is_owner,
        "manageable_member_ids": manageable_member_ids,
    }

    return render(request, "main/users.html", context)


# ---------------------------------------------------------
# CREATE TEAM MEMBER
# ---------------------------------------------------------

@login_required
@require_POST
def create_staff(request):
    """Create a team member and assign them to permitted outlets."""

    if request.content_type == "application/json":
        try:
            data = json.loads(request.body or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error("Invalid request data.")

        if not isinstance(data, dict):
            return _json_error("Invalid request data.")

        outlet_ids = data.get("outlet_ids", [])
    else:
        data = request.POST
        outlet_ids = data.getlist("outlet_ids")

    membership = _get_users_membership(request)

    if not membership:
        return _json_error(
            "Your organisation session has expired. Please sign in again.",
            403,
        )

    if not _can_manage_users(membership):
        return _json_error(
            "You do not have permission to create team members.",
            403,
        )

    selected_outlet = _get_users_current_outlet(request, membership)

    if not selected_outlet:
        return _json_error("No active outlet is selected.", 403)

    is_owner = membership.role.code == "owner"
    full_name = str(data.get("full_name") or "").strip()
    email = normalize_login_email(data.get("email"))
    role_id = data.get("role_id")

    if not full_name or len(full_name) > 150:
        return _json_error("Enter a valid team member name.")

    if not email:
        return _json_error("Enter a valid sign-in email address.")

    try:
        role_id = int(role_id)
    except (TypeError, ValueError):
        return _json_error("Please select a valid role.")

    role = (
        RoleMaster.objects.filter(
            pk=role_id,
            organisation=membership.organisation,
        )
        .prefetch_related("permissions")
        .first()
    )

    if not role:
        return _json_error(
            "The selected role does not belong to your organisation."
        )

    if not _can_assign_role(membership, role):
        return _json_error(
            "You cannot assign this role.",
            403,
        )

    # Owner may select multiple active outlets.
    # Admin and Manager are always restricted to the selected outlet.
    if is_owner:
        if not isinstance(outlet_ids, (list, tuple)) or not outlet_ids:
            return _json_error("Select at least one outlet.")

        try:
            outlet_ids = list({int(value) for value in outlet_ids})
        except (TypeError, ValueError):
            return _json_error("Invalid outlet selection.")

        allowed_ids = set(
            OutletMaster.objects.filter(
                organisation=membership.organisation,
                is_active=True,
                pk__in=outlet_ids,
            ).values_list("pk", flat=True)
        )

        if allowed_ids != set(outlet_ids):
            return _json_error(
                "One or more selected outlets are not available.",
                403,
            )
    else:
        outlet_ids = [selected_outlet.pk]

    try:
        with transaction.atomic():
            user = get_or_create_email_user(email)
            user = UserMaster.objects.select_for_update().get(pk=user.pk)
            if not user.is_active or user.is_staff or user.is_superuser:
                return _json_error("This email is unavailable for invitations.", 403)

            existing_membership = (
                OrganisationMembershipMaster.objects.select_for_update().filter(
                    organisation=membership.organisation,
                    user=user,
                ).first()
            )

            if existing_membership and (
                existing_membership.is_active
                or not existing_membership.invitation_expires_at
                or not _can_manage_target_member(membership, existing_membership, selected_outlet)
            ):
                return JsonResponse({
                    "ok": False, "field": "email",
                    "error": "This email already belongs to your organisation. Review the existing member’s outlet access in Users.",
                }, status=409)

            staff_membership = existing_membership or OrganisationMembershipMaster(
                organisation=membership.organisation, user=user,
            )
            if existing_membership and not is_owner and (
                existing_membership.role_id != role.pk
                or existing_membership.outlet_assignments.exclude(outlet=selected_outlet).exists()
            ):
                return _json_error("An organisation owner must renew this invitation.", 403)
            now = timezone.now()
            # Re-submitting a still-valid invitation must not send repeated email.
            if existing_membership and existing_membership.invitation_expires_at > now:
                return JsonResponse({
                    "ok": False, "field": "email",
                    "error": "An invitation is already pending for this email. The member can sign in using the original invitation.",
                }, status=409)
            staff_membership.role = role
            staff_membership.is_active = False
            staff_membership.invitation_expires_at = now + timedelta(days=7)
            staff_membership.display_name = full_name
            staff_membership.contact_email = email
            staff_membership.save()
            if is_owner and existing_membership:
                staff_membership.outlet_assignments.exclude(outlet_id__in=outlet_ids).delete()

            # Reactivate or create only the selected assignments.
            # Existing assignments to other outlets are preserved.
            for outlet_id in outlet_ids:
                UserOutletAssignmentMaster.objects.update_or_create(
                    membership=staff_membership,
                    outlet_id=outlet_id,
                    defaults={"is_active": True},
                )
            record_audit("staff.invited", membership.organisation_id, request.user.pk, staff_membership.pk)

            email_queued = PlatformSettingMaster.get_settings().member_welcome_email_enabled
            if email_queued:
                MemberWelcomeEmail.objects.create(
                    membership=staff_membership,
                    recipient=email,
                    invitation_expires_at=staff_membership.invitation_expires_at,
                )

    except IntegrityError:
        return _json_error("The invitation could not be saved. Please try again.")

    message = (
        "Invitation created. Minty will email the member their sign-in details."
        if email_queued
        else "Invitation created. Share the Organisation ID with the member. They can sign in with their email within seven days."
    )
    messages.success(request, message)
    if request.content_type != "application/json":
        return redirect("main:users")
    return JsonResponse({
        "ok": True,
        "message": message,
        "member": {
            "name": full_name,
            "email": email,
            "role": role.name,
        },
    }, status=201)


# ---------------------------------------------------------
# TEAM MEMBER EDITING AND ACCESS CONTROL
# ---------------------------------------------------------

def _can_manage_target_member(
    actor_membership,
    target_membership,
    selected_outlet,
):
    """Check whether the actor can manage this member in this outlet."""

    if target_membership.user_id == actor_membership.user_id:
        return False

    if target_membership.role.code in ("owner", "admin"):
        return False

    if not selected_outlet:
        return False

    # The target must have an assignment in the current outlet.
    # Inactive assignments are included so they can be reactivated.
    target_has_outlet_assignment = (
        target_membership.outlet_assignments.filter(
            outlet=selected_outlet
        ).exists()
    )

    if not target_has_outlet_assignment:
        return False

    # Owner and Admin can manage ordinary members assigned to this outlet.
    if actor_membership.role.code in ("owner", "admin"):
        return True

    # Other users need the staff.manage permission.
    if not actor_membership.role.permissions.filter(
        code="staff.manage"
    ).exists():
        return False

    # Managers cannot manage another Manager or a privileged role.
    if target_membership.role.code == "manager":
        return False

    if target_membership.role.permissions.filter(
        code="staff.manage"
    ).exists():
        return False

    return True


def _get_team_member_for_management(request, member_id):
    """Get the target member within the active organisation and outlet."""

    actor_membership = _get_users_membership(request)

    if not actor_membership:
        return None, None, None, _json_error(
            "Your organisation session has expired. Please sign in again.",
            403,
        )

    if not _can_manage_users(actor_membership):
        return None, None, None, _json_error(
            "You do not have permission to manage team members.",
            403,
        )

    selected_outlet = _get_users_current_outlet(
        request,
        actor_membership,
    )

    if not selected_outlet:
        return None, None, None, _json_error(
            "No active outlet is selected.",
            403,
        )

    try:
        member_id = int(member_id)
    except (TypeError, ValueError):
        return None, None, None, _json_error("Invalid team member.")

    target_membership = (
        OrganisationMembershipMaster.objects.filter(
            pk=member_id,
            organisation=actor_membership.organisation,
            role__organisation_id=F("organisation_id"),
            outlet_assignments__outlet=selected_outlet,
        )
        .select_related("user", "role", "organisation")
        .distinct()
        .first()
    )

    if not target_membership:
        return None, None, None, _json_error(
            "Team member not found in this outlet.",
            404,
        )

    if not _can_manage_target_member(
        actor_membership,
        target_membership,
        selected_outlet,
    ):
        return None, None, None, _json_error(
            "You do not have permission to modify this team member.",
            403,
        )

    return actor_membership, target_membership, selected_outlet, None


# ---------------------------------------------------------
# UPDATE TEAM MEMBER
# ---------------------------------------------------------

@login_required
@require_POST
def update_staff(request, member_id):
    """
    Update the organisation-level role.

    Owner can manage the member's complete outlet assignment list.
    Admin can edit the member's organisation role from the current outlet.
    """
    data = _json_body(request)

    (
        actor_membership,
        target_membership,
        selected_outlet,
        error,
    ) = _get_team_member_for_management(request, member_id)

    if error:
        return error

    if actor_membership.role.code not in {"owner", "admin"}:
        return _json_error("Organisation administrator access is required to change a role.", 403)

    try:
        role_id = int(data.get("role_id"))
    except (TypeError, ValueError):
        return _json_error("Please select a valid role.")

    role = (
        RoleMaster.objects.filter(
            pk=role_id,
            organisation=actor_membership.organisation,
        )
        .prefetch_related("permissions")
        .first()
    )

    if not role:
        return _json_error("The selected role is invalid.")

    if not _can_assign_role(actor_membership, role):
        return _json_error(
            "The Owner and Admin roles cannot be assigned here.",
            403,
        )

    # Only the Owner can edit the complete multi-outlet assignment list.
    if actor_membership.role.code == "owner":
        outlet_ids = data.get("outlet_ids", [])

        if not isinstance(outlet_ids, list):
            return _json_error("Invalid outlet selection.")

        try:
            outlet_ids = list({int(value) for value in outlet_ids})
        except (TypeError, ValueError):
            return _json_error("Invalid outlet selection.")

        if not outlet_ids:
            return _json_error("Select at least one outlet.")

        allowed_ids = set(
            OutletMaster.objects.filter(
                organisation=actor_membership.organisation,
                is_active=True,
                pk__in=outlet_ids,
            ).values_list("pk", flat=True)
        )

        if allowed_ids != set(outlet_ids):
            return _json_error(
                "One or more selected outlets are not available.",
                403,
            )

    else:
        # Admin/Manager cannot alter the member's other outlet assignments.
        outlet_ids = None

    try:
        with transaction.atomic():
            target_membership = (
                OrganisationMembershipMaster.objects.select_for_update()
                .select_related("user", "role", "organisation")
                .get(
                    pk=target_membership.pk,
                    organisation=actor_membership.organisation,
                )
            )

            if not _can_manage_target_member(
                actor_membership,
                target_membership,
                selected_outlet,
            ):
                return _json_error(
                    "You no longer have permission to modify this member.",
                    403,
                )

            # Role belongs to the organisation, so this change applies
            # to the member in every outlet.
            target_membership.role = role
            target_membership.save(update_fields=["role"])
            record_audit("staff.role_changed", actor_membership.organisation_id, request.user.pk, target_membership.pk)

            if outlet_ids is not None:
                # Owner explicitly submits the complete outlet selection.
                target_membership.outlet_assignments.exclude(
                    outlet_id__in=outlet_ids
                ).delete()

                for outlet_id in outlet_ids:
                    UserOutletAssignmentMaster.objects.get_or_create(
                        membership=target_membership,
                        outlet_id=outlet_id,
                    )

            # Admin/Manager do not change outlet assignments here.

    except OrganisationMembershipMaster.DoesNotExist:
        return _json_error("Team member not found.", 404)

    except IntegrityError:
        return _json_error(
            "The changes could not be saved. Please try again."
        )

    message = "Team member updated successfully."
    messages.success(request, message)
    return JsonResponse({
        "ok": True,
        "message": message,
    })


# ---------------------------------------------------------
# ACTIVATE / DEACTIVATE ACCESS IN CURRENT OUTLET
# ---------------------------------------------------------

@login_required
@require_POST
@transaction.atomic
def toggle_staff_access(request, member_id):
    """
    Activate or deactivate this member's assignment in the current outlet.

    This does NOT deactivate the organisation membership and does NOT
    affect assignments in any other outlet.
    """
    data = _json_body(request)
    active = data.get("active")

    if not isinstance(active, bool):
        return _json_error("Invalid access status.")

    (
        actor_membership,
        target_membership,
        selected_outlet,
        error,
    ) = _get_team_member_for_management(request, member_id)

    if error:
        return error

    target_membership = OrganisationMembershipMaster.objects.select_for_update().filter(
        pk=target_membership.pk, organisation_id=actor_membership.organisation_id,
    ).first()
    if not target_membership or not _can_manage_target_member(actor_membership, target_membership, selected_outlet):
        return _json_error("You no longer have permission to modify this member.", 403)

    assignment = (
        UserOutletAssignmentMaster.objects.select_for_update().filter(
            membership=target_membership,
            outlet=selected_outlet,
        ).first()
    )

    if not assignment:
        return _json_error(
            "This team member is not assigned to the selected outlet.",
            404,
        )

    if assignment.is_active == active:
        return JsonResponse({
            "ok": True,
            "message": (
                "Outlet access is already active."
                if active
                else "Outlet access is already inactive."
            ),
            "active": active,
        })

    assignment.is_active = active
    assignment.save(update_fields=["is_active"])
    record_audit("staff.outlet_enabled" if active else "staff.outlet_disabled",
                 actor_membership.organisation_id, request.user.pk, assignment.pk)

    message = "Outlet access activated." if active else "Outlet access deactivated."
    messages.success(request, message)
    return JsonResponse({
        "ok": True,
        "message": message,
        "active": active,
    })
