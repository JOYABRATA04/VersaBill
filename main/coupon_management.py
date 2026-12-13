"""Organisation coupon workflows for VersaBill.

Customer and invoice models are not yet present in the supplied project models.
The service therefore accepts a customer reference (normally phone number) and
bill reference from the POS checkout layer. No customer FK is guessed here.
"""

import secrets
import string
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Sum, Q
from django.http import JsonResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST, require_http_methods

from .models import (
    CouponMaster,
    CouponCodeMaster,
    CouponRedemptionMaster,
    OutletMaster,
    MenuCategoryMaster,
    MenuItemMaster,
)

MONEY_PLACES = Decimal("0.01")
CODE_ALPHABET = string.ascii_uppercase + string.digits


def _decimal(value, field_name, default=None):
    if value in (None, ""):
        return default
    try:
        return Decimal(str(value)).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({field_name: "Enter a valid amount."})


def _optional_int(value, field_name, default=None, minimum=1, maximum=None):
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field_name: "Enter a whole number."})
    if number < minimum or (maximum is not None and number > maximum):
        message = f"Enter a value from {minimum} to {maximum}." if maximum else f"Enter at least {minimum}."
        raise ValidationError({field_name: message})
    return number


def _parse_datetime(value, field_name):
    if not value:
        raise ValidationError({field_name: "This date and time is required."})
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError({field_name: "Enter a valid date and time."})
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _selected_ids(post, field_name):
    values = post.getlist(field_name)
    result = []
    for value in values:
        try:
            result.append(int(value))
        except (TypeError, ValueError):
            raise ValidationError({field_name: "One or more selected values are invalid."})
    return list(dict.fromkeys(result))


def _generate_code(prefix=""):
    prefix = "".join(ch for ch in (prefix or "").upper() if ch in CODE_ALPHABET)[:10]
    suffix = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{prefix}-{suffix}" if prefix else suffix


def _create_codes(coupon, mode, manual_code="", prefix="", quantity=1):
    if mode == "manual":
        code = (manual_code or "").strip().upper()
        if CouponCodeMaster.objects.filter(organisation=coupon.organisation, code=code).exists():
            raise ValidationError({"code": "This code is already in use by another coupon in this organisation."})
        CouponCodeMaster.objects.create(organisation=coupon.organisation, coupon=coupon, code=code)
        return [code]

    codes = set()
    attempts = 0
    while len(codes) < quantity:
        codes.add(_generate_code(prefix))
        attempts += 1
        if attempts > quantity * 20:
            raise ValidationError("Could not generate enough unique codes. Try a different prefix.")

    existing = set(
        CouponCodeMaster.objects.filter(organisation=coupon.organisation, code__in=codes)
        .values_list("code", flat=True)
    )
    codes.difference_update(existing)
    if len(codes) != quantity:
        return _create_codes(coupon, mode, prefix=prefix, quantity=quantity)

    CouponCodeMaster.objects.bulk_create([
        CouponCodeMaster(organisation=coupon.organisation, coupon=coupon, code=code) for code in sorted(codes)
    ], batch_size=500)
    return sorted(codes)


def coupons_page(request):
    organisation = request.workspace_organisation
    outlet = None if request.workspace_organisation_scope else request.workspace_outlet
    coupon_filter = Q(organisation=organisation)
    redemption_filter = Q(codes__redemptions__status=CouponRedemptionMaster.STATUS_REDEEMED)
    if outlet:
        coupon_filter &= Q(applicable_outlets__isnull=True) | Q(applicable_outlets=outlet)
        redemption_filter &= Q(codes__redemptions__outlet=outlet)
    coupons = (
        CouponMaster.objects.filter(coupon_filter)
        .prefetch_related("codes", "applicable_outlets")
        .annotate(
            used_count=Count(
                "codes__redemptions",
                filter=redemption_filter,
                distinct=True,
            )
        )
    )
    active_count = CouponMaster.objects.filter(coupon_filter, is_active=True).distinct().count()
    redemptions = CouponRedemptionMaster.objects.filter(
        organisation=organisation,
        status=CouponRedemptionMaster.STATUS_REDEEMED,
    )
    if outlet:
        redemptions = redemptions.filter(outlet=outlet)
    redemption_stats = redemptions.aggregate(total=Count("id"), discount=Sum("discount_amount"))

    return render(request, "main/coupons.html", {
        "page_name": "coupons",
        "coupons": coupons,
        "active_coupon_count": active_count,
        "redemption_count": redemption_stats["total"] or 0,
        "discount_given": redemption_stats["discount"] or Decimal("0.00"),
        "outlets": OutletMaster.objects.filter(organisation=organisation),
        "categories": MenuCategoryMaster.objects.filter(organisation=organisation),
        "items": MenuItemMaster.objects.filter(organisation=organisation).select_related("category"),
    })


@login_required
@require_POST
def create_coupon(request, coupon_id=None):
    organisation = request.workspace_organisation
    try:
        name = (request.POST.get("name") or "").strip()
        if not name:
            raise ValidationError({"name": "Coupon name is required."})

        discount_type = request.POST.get("discount_type", CouponMaster.DISCOUNT_PERCENTAGE)
        if discount_type not in dict(CouponMaster.DISCOUNT_CHOICES):
            raise ValidationError({"discount_type": "Select a valid discount type."})

        discount_value = _decimal(request.POST.get("discount_value"), "discount_value")
        max_discount = _decimal(request.POST.get("max_discount"), "max_discount")
        minimum_bill = _decimal(request.POST.get("min_purchase"), "min_purchase", Decimal("0.00"))
        usage_limit = _optional_int(request.POST.get("usage_limit"), "usage_limit", default=None)
        per_customer_limit = _optional_int(request.POST.get("per_customer_limit"), "per_customer_limit", default=None)
        valid_from = _parse_datetime(request.POST.get("valid_from"), "valid_from")
        valid_until = _parse_datetime(request.POST.get("valid_until"), "valid_until")

        if request.POST.get("customer_scope", "everyone") == "selected":
            raise ValidationError(
                "Selected-customer coupons are not available yet because this project does not currently contain a CustomerMaster model. Choose All customers."
            )

        item_scope = request.POST.get("item_scope", "all")
        scope_map = {"all": CouponMaster.SCOPE_ALL, "categories": CouponMaster.SCOPE_CATEGORIES, "products": CouponMaster.SCOPE_ITEMS}
        if item_scope not in scope_map:
            raise ValidationError({"item_scope": "Select a valid item scope."})

        outlet_scope = request.POST.get("outlet_scope", "all")
        if outlet_scope not in ("all", "selected"):
            raise ValidationError({"outlet_scope": "Select a valid outlet scope."})

        outlet_ids = _selected_ids(request.POST, "outlets") if outlet_scope == "selected" else []
        category_ids = _selected_ids(request.POST, "categories") if item_scope == "categories" else []
        item_ids = _selected_ids(request.POST, "products") if item_scope == "products" else []

        if outlet_scope == "selected" and not outlet_ids:
            raise ValidationError({"outlets": "Select at least one outlet."})
        if item_scope == "categories" and not category_ids:
            raise ValidationError({"categories": "Select at least one category."})
        if item_scope == "products" and not item_ids:
            raise ValidationError({"products": "Select at least one item."})

        if outlet_ids and OutletMaster.objects.filter(organisation=organisation, pk__in=outlet_ids).count() != len(outlet_ids):
            raise ValidationError({"outlets": "One or more outlets do not belong to this organisation."})
        if category_ids and MenuCategoryMaster.objects.filter(organisation=organisation, pk__in=category_ids).count() != len(category_ids):
            raise ValidationError({"categories": "One or more categories do not belong to this organisation."})
        if item_ids and MenuItemMaster.objects.filter(organisation=organisation, pk__in=item_ids).count() != len(item_ids):
            raise ValidationError({"products": "One or more items do not belong to this organisation."})

        code_mode = request.POST.get("code_mode", "manual") if coupon_id is None else "manual"
        if code_mode not in ("manual", "auto"):
            raise ValidationError({"code_mode": "Select a valid code method."})
        quantity = _optional_int(request.POST.get("code_quantity"), "code_quantity", default=1, minimum=1, maximum=10000)
        if code_mode == "manual" and coupon_id is None:
            manual_code = (request.POST.get("code") or "").strip().upper()
            if not manual_code:
                raise ValidationError({"code": "Enter a coupon code."})
            if not re_full_code(manual_code):
                raise ValidationError({"code": "Use 3–24 letters, numbers, hyphens or underscores."})
        else:
            manual_code = ""

        coupon = CouponMaster(
            organisation=organisation,
            name=name,
            discount_type=discount_type,
            discount_value=discount_value,
            max_discount=max_discount if discount_type == CouponMaster.DISCOUNT_PERCENTAGE else None,
            minimum_bill_amount=minimum_bill,
            total_redemption_limit=usage_limit,
            per_customer_limit=per_customer_limit,
            recommend_in_pos=request.POST.get("recommend_in_pos") in ("on", "true", "1"),
            first_order_only=request.POST.get("first_order_only") in ("on", "true", "1"),
            valid_from=valid_from,
            valid_until=valid_until,
            item_scope=scope_map[item_scope],
            created_by=request.user,
        )
        with transaction.atomic():
            if coupon_id is not None:
                existing = get_object_or_404(CouponMaster.objects.select_for_update(), pk=coupon_id, organisation=organisation)
                for field in ("name", "discount_type", "discount_value", "max_discount", "minimum_bill_amount", "total_redemption_limit", "per_customer_limit", "recommend_in_pos", "first_order_only", "valid_from", "valid_until", "item_scope"):
                    setattr(existing, field, getattr(coupon, field))
                coupon = existing
                used = CouponRedemptionMaster.objects.filter(coupon_code__coupon=coupon, status=CouponRedemptionMaster.STATUS_REDEEMED)
                if usage_limit is not None and used.count() > usage_limit:
                    raise ValidationError({"usage_limit": "Cannot set the limit below existing redemptions."})
            coupon.full_clean()
            coupon.save()
            coupon.applicable_outlets.set(outlet_ids)
            coupon.applicable_categories.set(category_ids)
            coupon.applicable_items.set(item_ids)
            created_codes = []
            if coupon_id is None:
                created_codes = _create_codes(coupon, code_mode, manual_code=manual_code,
                    prefix=request.POST.get("code_prefix", ""), quantity=quantity)

        return JsonResponse({
            "ok": True,
            "message": "Coupon updated successfully." if coupon_id is not None else "Coupon created successfully.",
            "coupon_id": coupon.pk,
            "codes": created_codes[:20],
            "code_count": len(created_codes),
        })
    except ValidationError as exc:
        if hasattr(exc, "message_dict"):
            errors = exc.message_dict
        else:
            errors = {"__all__": exc.messages}
        return JsonResponse({"ok": False, "errors": errors}, status=400)
    except IntegrityError:
        return JsonResponse({"ok": False, "errors": {"code": ["A duplicate coupon code was detected. Please try again."]}}, status=409)


def re_full_code(code):
    import re
    return bool(re.fullmatch(r"[A-Z0-9_-]{3,24}", code))


@login_required
@require_POST
def toggle_coupon(request, coupon_id):
    coupon = get_object_or_404(CouponMaster, pk=coupon_id, organisation=request.workspace_organisation)
    coupon.is_active = not coupon.is_active
    coupon.save(update_fields=["is_active", "updated_at"])
    return JsonResponse({"ok": True, "is_active": coupon.is_active, "message": "Coupon status updated."})


def _money(value):
    return Decimal(str(value or "0")).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def _eligible_cart(coupon, organisation, cart_items, fallback_subtotal):
    if coupon.item_scope == CouponMaster.SCOPE_ALL:
        return fallback_subtotal, None
    if not cart_items:
        raise ValidationError("Cart line items are required to validate this item-restricted coupon.")

    normalized = []
    item_ids = set()
    for line in cart_items:
        try:
            item_id = int(line.get("item_id"))
            quantity = Decimal(str(line.get("quantity", "1")))
            unit_price = _money(line.get("unit_price", "0"))
        except (AttributeError, TypeError, ValueError, InvalidOperation):
            raise ValidationError("Cart items must contain item_id, quantity and unit_price.")
        if quantity <= 0 or unit_price < 0:
            raise ValidationError("Cart quantity must be positive and item price cannot be negative.")
        item_ids.add(item_id)
        normalized.append((item_id, quantity, unit_price))

    # Bound the lookup to this cart. Reuse this exact eligibility decision
    # for allocation so validation and tax cannot disagree about eligible lines.
    item_map = dict(MenuItemMaster.objects.filter(
        organisation=organisation, pk__in=item_ids, is_active=True,
    ).values_list("pk", "category_id"))
    if len(item_map) != len(item_ids):
        raise ValidationError("The cart contains an item that is unavailable in this organisation.")

    if coupon.item_scope == CouponMaster.SCOPE_ITEMS:
        eligible_ids = set(coupon.applicable_items.filter(pk__in=item_ids).values_list("pk", flat=True))
    else:
        allowed_categories = set(coupon.applicable_categories.filter(
            pk__in=set(item_map.values()),
        ).values_list("pk", flat=True))
        eligible_ids = {pk for pk, category in item_map.items() if category in allowed_categories}

    eligible_total = sum(
        (quantity * unit_price for item_id, quantity, unit_price in normalized if item_id in eligible_ids),
        Decimal("0.00"),
    )
    if eligible_total <= 0:
        raise ValidationError("This coupon does not apply to any items in the current bill.")
    return _money(eligible_total), eligible_ids


def validate_coupon(
    *, organisation, code, bill_subtotal, outlet=None, cart_items=None,
    customer_reference="", is_first_order=None, now=None, preview_candidate=None,
):
    """Validate a code and calculate its discount. Safe to call from POS views.

    cart_items format: [{"item_id": 12, "quantity": "2", "unit_price": "150.00"}]
    customer_reference should be the customer's normalized phone/customer key.
    """
    now = now or timezone.now()
    normalized_code = (code or "").strip().upper()
    if not normalized_code:
        raise ValidationError("Enter a coupon code.")

    code_obj = preview_candidate
    if code_obj is None:
        code_obj = CouponCodeMaster.objects.select_related("coupon").filter(
            organisation=organisation, coupon__organisation=organisation,
            code=normalized_code, is_active=True, coupon__is_active=True,
        ).first()
    if not code_obj:
        raise ValidationError("This coupon code is invalid or inactive.")

    coupon = code_obj.coupon
    if preview_candidate is not None and (
        code_obj.code != normalized_code or code_obj.organisation_id != organisation.pk
        or coupon.organisation_id != organisation.pk or not code_obj.is_active or not coupon.is_active
    ):
        raise ValidationError("This coupon code is invalid or inactive.")
    if now < coupon.valid_from or now > coupon.valid_until:
        raise ValidationError("This coupon is not currently within its validity period.")
    if outlet is None:
        raise ValidationError("An outlet is required to validate this coupon.")
    if outlet.organisation_id != organisation.pk:
        raise ValidationError("The selected outlet does not belong to this organisation.")
    if not outlet.is_active:
        raise ValidationError("The selected outlet is inactive.")
    if preview_candidate is not None:
        selected_outlet_ids = {entry.pk for entry in coupon.applicable_outlets.all()}
        outlet_eligible = not selected_outlet_ids or outlet.pk in selected_outlet_ids
    else:
        selected_outlets = coupon.applicable_outlets.all()
        outlet_eligible = not selected_outlets.exists() or selected_outlets.filter(pk=outlet.pk).exists()
    if not outlet_eligible:
        raise ValidationError("This coupon is not valid at the selected outlet.")

    subtotal = _money(bill_subtotal)
    if subtotal < coupon.minimum_bill_amount:
        raise ValidationError(f"Minimum bill amount is ₹{coupon.minimum_bill_amount:.2f}.")

    if coupon.first_order_only and is_first_order is not True:
        if is_first_order is None:
            raise ValidationError("First-order eligibility could not be verified for this customer.")
        raise ValidationError("This coupon is valid only on a customer's first order.")

    redeemed_qs = CouponRedemptionMaster.objects.filter(
        coupon_code__coupon=coupon,
        status=CouponRedemptionMaster.STATUS_REDEEMED,
    )
    if coupon.total_redemption_limit is not None and redeemed_qs.count() >= coupon.total_redemption_limit:
        raise ValidationError("This coupon has reached its total redemption limit.")

    customer_reference = (customer_reference or "").strip()
    if coupon.per_customer_limit:
        if not customer_reference:
            raise ValidationError("A customer reference (normally the customer's phone number) is required for this coupon.")
        customer_uses = redeemed_qs.filter(customer_reference=customer_reference).count()
        if customer_uses >= coupon.per_customer_limit:
            raise ValidationError("This customer has already reached the coupon usage limit.")

    eligible_subtotal, eligible_ids = _eligible_cart(coupon, organisation, cart_items, subtotal)
    if coupon.discount_type == CouponMaster.DISCOUNT_PERCENTAGE:
        discount = (eligible_subtotal * coupon.discount_value / Decimal("100")).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
        if coupon.max_discount is not None:
            discount = min(discount, coupon.max_discount)
    else:
        discount = min(coupon.discount_value, eligible_subtotal)

    discount = min(discount, eligible_subtotal)
    if discount <= 0:
        raise ValidationError("The calculated coupon discount is zero.")

    return {
        "valid": True,
        "coupon": coupon,
        "coupon_code": code_obj,
        "code": code_obj.code,
        "bill_subtotal": subtotal,
        "eligible_subtotal": eligible_subtotal,
        "eligible_item_ids": eligible_ids,
        "discount_amount": _money(discount),
        "payable_subtotal": _money(subtotal - discount),
    }


@transaction.atomic
def redeem_coupon(
    *, organisation, code, bill_reference, bill_subtotal, outlet=None,
    cart_items=None, customer_reference="", is_first_order=None, user=None,
):
    """Record one redemption. The coupon row lock serializes its usage checks."""
    if not bill_reference:
        raise ValidationError("A bill reference is required to record a coupon redemption.")

    normalized_code = (code or "").strip().upper()
    code_obj = CouponCodeMaster.objects.select_for_update().select_related("coupon").filter(
        organisation=organisation,
        coupon__organisation=organisation,
        code=normalized_code,
        is_active=True,
    ).first()
    if not code_obj:
        raise ValidationError("This coupon code is invalid or inactive.")

    coupon = CouponMaster.objects.select_for_update().get(pk=code_obj.coupon_id)
    if CouponRedemptionMaster.objects.filter(
        organisation=organisation,
        bill_reference=bill_reference,
    ).exists():
        raise ValidationError("A coupon has already been recorded for this bill.")

    result = validate_coupon(
        organisation=organisation,
        code=normalized_code,
        bill_subtotal=bill_subtotal,
        outlet=outlet,
        cart_items=cart_items,
        customer_reference=customer_reference,
        is_first_order=is_first_order,
    )
    redemption = CouponRedemptionMaster.objects.create(
        coupon_code=code_obj,
        organisation=organisation,
        outlet=outlet,
        customer_reference=(customer_reference or "").strip(),
        bill_reference=str(bill_reference).strip(),
        bill_subtotal=result["bill_subtotal"],
        discount_amount=result["discount_amount"],
        created_by=user if getattr(user, "is_authenticated", False) else None,
    )
    result["redemption"] = redemption
    return result


@transaction.atomic
def reverse_coupon_redemption(*, organisation, bill_reference, reason="Bill cancelled/refunded"):
    """Reverse a coupon redemption when its bill is cancelled/refunded.

    Reversed rows remain in the ledger but no longer count toward usage limits.
    """
    redemption = CouponRedemptionMaster.objects.select_for_update().filter(
        organisation=organisation,
        bill_reference=bill_reference,
    ).first()
    if not redemption:
        return False
    if redemption.status == CouponRedemptionMaster.STATUS_REVERSED:
        return True
    redemption.status = CouponRedemptionMaster.STATUS_REVERSED
    redemption.reversed_at = timezone.now()
    redemption.reversal_reason = (reason or "")[:250]
    redemption.save(update_fields=["status", "reversed_at", "reversal_reason"])
    return True


@login_required
@require_http_methods(["GET", "POST"])
def edit_coupon(request, coupon_id):
    if request.method == "POST":
        return create_coupon(request, coupon_id=coupon_id)
    coupon = get_object_or_404(CouponMaster, pk=coupon_id, organisation=request.workspace_organisation)
    outlets = list(coupon.applicable_outlets.values_list("pk", flat=True))
    return JsonResponse({"ok": True, "coupon": {
        "name": coupon.name, "discount_type": coupon.discount_type,
        "discount_value": str(coupon.discount_value), "max_discount": str(coupon.max_discount) if coupon.max_discount is not None else "",
        "min_purchase": str(coupon.minimum_bill_amount), "usage_limit": coupon.total_redemption_limit,
        "per_customer_limit": coupon.per_customer_limit, "recommend_in_pos": coupon.recommend_in_pos, "first_order_only": coupon.first_order_only,
        "valid_from": timezone.localtime(coupon.valid_from).strftime("%Y-%m-%dT%H:%M"),
        "valid_until": timezone.localtime(coupon.valid_until).strftime("%Y-%m-%dT%H:%M"),
        "outlet_scope": "selected" if outlets else "all", "outlets": outlets,
        "item_scope": {CouponMaster.SCOPE_ALL: "all", CouponMaster.SCOPE_CATEGORIES: "categories", CouponMaster.SCOPE_ITEMS: "products"}[coupon.item_scope],
        "categories": list(coupon.applicable_categories.values_list("pk", flat=True)),
        "products": list(coupon.applicable_items.values_list("pk", flat=True)),
        "code_count": coupon.codes.count(),
    }})
