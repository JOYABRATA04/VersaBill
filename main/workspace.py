
"""Shared, tenant-scoped context for the authenticated application shell."""

from datetime import timedelta
from math import ceil

from django.core import signing
from django.db.models import F, Q
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from . import live
from .access_control import (
    can_switch_outlets, get_active_membership, get_allowed_outlets, has_permission,
    organisation_scope_active, role_permission_codes, workspace_required,
)

from .models import (
    InventoryStockBalanceMaster, KitchenTicketMaster, NotificationMaster, OrderMaster,
    PermissionMaster,
)


def workspace_context(request):
    """Expose only the signed-in user's active organisation and allowed outlets."""

    empty = {
        "workspace_membership": None,
        "workspace_organisation": None,
        "workspace_outlets": [],
        "workspace_selected_outlet": None,
        "workspace_can_switch_outlet": False,
        "workspace_is_organisation_admin": False,
        "workspace_profile_name": "",
        "workspace_profile_initials": "",
        "workspace_trial_days_remaining": None,
        "workspace_nav": {},
        "workspace_organisation_scope": False,
        "workspace_can_view_organisation": False,
    }

    match = getattr(request, "resolver_match", None)
    if match and (match.namespace != "main" or match.url_name == "auth"):
        return empty

    user = getattr(request, "user", None)

    if not user or not user.is_authenticated:
        return empty

    membership = getattr(request, "workspace_membership", None) or get_active_membership(request)

    if not membership:
        return empty

    organisation = membership.organisation
    role = membership.role

    # Temporary role-based classification.
    # We will migrate actual authorisation to permission policies.
    is_admin = role.code in ("owner", "admin", "manager")

    # Retrieve only outlets belonging to this organisation.
    outlets_qs = getattr(request, "workspace_outlets", None)
    if outlets_qs is None:
        outlets_qs = get_allowed_outlets(membership)

    can_switch_outlet = can_switch_outlets(membership)
    current = getattr(request, "workspace_outlet", None)
    if current and not can_switch_outlet and match and match.url_name != "print-settings":
        outlets = [current]
    else:
        outlets = list(outlets_qs)
    organisation_scope = getattr(request, "workspace_organisation_scope", None)
    if organisation_scope is None:
        organisation_scope = organisation_scope_active(request, membership, outlets_qs)

    # Validate the selected outlet against the user's allowed outlets.
    selected_outlet_id = request.session.get("active_outlet_id")

    selected_outlet = next(
        (
            outlet for outlet in outlets
            if str(outlet.pk) == str(selected_outlet_id)
        ),
        None,
    )

    owner = role.code == "owner"
    codes = set(PermissionMaster.objects.values_list("code", flat=True)) if owner else role_permission_codes(membership)
    has_outlet = bool(selected_outlet) and not organisation_scope
    nav = {
        "dashboard": "dashboard.view" in codes and (has_outlet or organisation_scope),
        "pos": "pos.use" in codes and has_outlet,
        "orders": "orders.view" in codes and has_outlet,
        "kitchen": has_outlet and (owner or "kitchen.view" in codes or "orders.view" in codes),
        "products": "products.view" in codes,
        "products_outlet": "products.view" in codes and has_outlet,
        "inventory": "inventory.view" in codes and (has_outlet or organisation_scope),
        "customers": "customers.view" in codes and has_outlet,
        "staff": "staff.manage" in codes and (has_outlet or organisation_scope),
        "permissions": owner and "staff.manage" in codes,
        "reports": "reports.view" in codes and (has_outlet or organisation_scope),
        "finance": ("finance.view" in codes or (
            role.code in {"owner", "admin"} and "orders.view" in codes
        )) and (has_outlet or organisation_scope),
        "organisation": owner,
        "outlet": role.code in ("owner", "admin", "manager") and (has_outlet or organisation_scope),
        "tax": "settings.manage" in codes,
        "settings": "settings.manage" in codes and has_outlet,
        "print": "settings.manage" in codes and (has_outlet or organisation_scope),
        "payment_types": owner,
    }
    # Profile information.
    full_name = (
        membership.display_name
        or user.get_full_name().strip()
        or user.login_email
        or user.username
    )

    initials = "".join(
        part[0] for part in full_name.split()[:2]
    ).upper() or "VB"

    # Subscription information.
    # This is a temporary lookup; a dedicated subscription service
    # will be introduced in the subscription implementation phase.
    now = timezone.now()

    subscription = getattr(request, "workspace_subscription", None)
    grant = getattr(request, "workspace_license", None)
    locks = {name: not getattr(grant, name) for name in grant.FEATURES} if grant else {}

    trial_days_remaining = None

    if (
        is_admin
        and subscription
        and subscription.status == "trial"
    ):
        remaining_seconds = (
            subscription.ends_at - now
        ).total_seconds()

        trial_days_remaining = max(
            0,
            ceil(remaining_seconds / 86400),
        )

    stream = ""
    deadlines = []
    if grant and subscription:
        stream = live.ticket(
            request, membership, selected_outlet if has_outlet else None,
            grant.kitchen and nav["kitchen"], grant.inventory and nav["inventory"], subscription,
        )
        if role.code in ("owner", "admin"):
            # Changes caused by the clock need one wake-up at each boundary.
            dates = [subscription.ends_at - timedelta(days=d) for d in (7, 1, 0)]
            if grant.source == "payment":
                dates.append(max(subscription.starts_at, grant.issued_at) + timedelta(days=1))
            deadlines = [str(int(d.timestamp() * 1000)) for d in dates if now < d <= now + timedelta(hours=12)]

    return {
        **empty,
        "workspace_live": stream,
        "workspace_start": str(getattr(request, "scope", {}).get("minty_start", 0)),
        "workspace_seen": str(int(membership.notifications_seen_at.timestamp() * 1e6)) if membership.notifications_seen_at else "0",
        "workspace_deadlines": ",".join(deadlines),
        "plan_locks": locks,
        "plan_name": grant.plan_name if grant else "",
        "workspace_membership": membership,
        "workspace_nav": nav,
        "workspace_organisation_scope": organisation_scope,
        "workspace_can_view_organisation": role.code == "owner" and len(outlets) > 1,
        "workspace_organisation": organisation,
        "workspace_outlets": outlets,
        "workspace_selected_outlet": selected_outlet,
        "workspace_can_switch_outlet": can_switch_outlet,
        "workspace_is_organisation_admin": is_admin,
        "workspace_profile_name": full_name,
        "workspace_profile_initials": initials,
        "workspace_trial_days_remaining": trial_days_remaining,
    }

@never_cache
@workspace_required(require_outlet=False, allow_organisation_scope=True, api=True)
@require_http_methods(["GET", "POST"])
def notification_feed(request):
    """A small live inbox. A read receipt belongs to one membership, never the broadcast."""
    member = request.workspace_membership
    now = timezone.now()
    scope = str(member.pk)
    if request.GET.get("member") != scope:
        return JsonResponse({"error": "Workspace changed. Reload this page."}, status=409)
    if request.method == "POST":
        try:
            stamp = signing.loads(request.POST.get("cursor", ""), salt="minty.inbox." + scope, max_age=live.LIFETIME)
            seen = parse_datetime(stamp)
        except (signing.BadSignature, ValueError, TypeError):
            return JsonResponse({"error": "Refresh the notification panel."}, status=400)
        if not seen or seen > now:
            return JsonResponse({"error": "Invalid read time."}, status=400)
        changed = type(member).objects.filter(pk=member.pk, user_id=request.user.pk).filter(
            Q(notifications_seen_at__isnull=True) | Q(notifications_seen_at__lt=seen),
        ).update(notifications_seen_at=seen)
        if changed:
            live.publish(f"read:{member.pk}")
        return JsonResponse({"ok": True})

    seen = member.notifications_seen_at
    org = member.organisation
    grant = request.workspace_license
    expanded = request.GET.get("open") == "1"
    entries = []

    def add(title, message, at, kind="info", target=None, read=False):
        entries.append({
            "title": title, "message": message, "created_at": at, "kind": kind,
            "link": reverse("main:" + target) if target else "",
            "unread": not read and (not seen or at > seen),
            "recent": at > now - timedelta(minutes=1),
        })

    # Only local routes chosen here are actionable. Never copy an arbitrary
    # stored URL or HTML into a workspace.
    notices = NotificationMaster.objects.filter(
        Q(recipient_id=request.user.pk) | Q(recipient__isnull=True),
        organisation=org, created_at__lte=now,
    ).order_by("-created_at", "-pk")
    if expanded:
        for row in notices.values("title", "message", "kind", "created_at", "read_at")[:10]:
            add(row["title"], row["message"], row["created_at"], row["kind"], read=bool(row["read_at"]))
    else:
        # Skip loading message bodies and downstream queries for a lit bell.
        if seen:
            notices = notices.filter(created_at__gt=seen)
        if notices.filter(read_at__isnull=True).exists():
            return JsonResponse({"unread": True})

    if member.role.code in ("owner", "admin"):
        term = request.workspace_subscription
        target = "organisation-settings" if member.role.code == "owner" else None
        activated = max(grant.issued_at, term.starts_at)
        if grant.source == "payment" and activated >= now - timedelta(days=1):
            add("Plan activated", f"{grant.plan_name} is active for {org.name}.", activated, "success", target)
        if term.ends_at <= now + timedelta(days=7):
            end = timezone.localtime(term.ends_at).strftime("%d %b, %I:%M %p %Z")
            threshold = 1 if term.ends_at <= now + timedelta(days=1) else 7
            add("Subscription ending soon", f"{grant.plan_name} ends on {end}.",
                max(term.starts_at, term.ends_at - timedelta(days=threshold)), "warning", target)

    if not expanded and any(row["unread"] for row in entries):
        return JsonResponse({"unread": True})

    outlet = request.session.get("active_outlet_id")
    if outlet and not request.workspace_organisation_scope:
        allowed = request.workspace_outlets.filter(pk=outlet).values("pk")
        if grant.kitchen and has_permission(member, "kitchen.view"):
            since = now - timedelta(days=1)
            if seen and not expanded:
                since = max(since, seen)
            tickets = KitchenTicketMaster.objects.filter(
                order__organisation=org, order__outlet_id__in=allowed, status="new",
                created_at__gte=since, created_at__lte=now,
            ).exclude(order__status=OrderMaster.Status.CANCELLED)
            if not expanded and tickets.exists():
                return JsonResponse({"unread": True})
            ticket = tickets.order_by("-created_at").values(
                "number", "created_at", "order__outlet__name",
            ).first() if expanded else None
            if ticket:
                add("New kitchen ticket", f"KOT {ticket['number']} · {ticket['order__outlet__name']}",
                    ticket["created_at"], target="kitchen")
        if grant.inventory and has_permission(member, "inventory.view"):
            low = InventoryStockBalanceMaster.objects.filter(
                outlet_id__in=allowed, item__organisation=org, item__track_inventory=True, item__is_active=True,
            ).filter(Q(quantity_on_hand__lte=F("reorder_level")) | Q(quantity_on_hand__lte=0)).order_by(
                "-updated_at", "-pk",
            )
            if not expanded:
                # A closed bell needs only existence, never the item list.
                if seen:
                    low = low.filter(updated_at__gt=seen)
                return JsonResponse({"unread": any(row["unread"] for row in entries) or low.exists()})
            for item in low.values("item__name", "updated_at")[:3]:
                add("Low stock", item["item__name"], item["updated_at"], "warning", "inventory")

    entries.sort(key=lambda row: row["created_at"], reverse=True)
    unread = any(row["unread"] for row in entries)
    if not expanded:
        return JsonResponse({"unread": unread})
    return JsonResponse({
        "unread": unread, "cursor": signing.dumps(now.isoformat(), salt="minty.inbox." + scope),
        "html": render_to_string("main/footer.html#inbox", {"workspace_notifications": entries}),
    })
