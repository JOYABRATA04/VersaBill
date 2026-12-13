"""Suggest only explicitly public, single-code campaigns; never redeem on preview."""
from django.core.exceptions import ValidationError
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from ..models import CouponMaster, CouponCodeMaster, CouponRedemptionMaster
from .pricing import first_order_eligible, price_quote

MAX_RECOMMENDED_CAMPAIGNS = 5

def has_active_coupons(organisation, outlet, currency):
    """Whether any code could be redeemed at this outlet right now (one query)."""
    if currency != 'INR':
        return False
    now = timezone.now()
    redeemed = CouponRedemptionMaster.objects.filter(
        coupon_code__coupon=OuterRef('pk'), status=CouponRedemptionMaster.STATUS_REDEEMED,
    ).order_by().values('coupon_code__coupon').annotate(total=Count('pk')).values('total')
    return CouponMaster.objects.filter(
        organisation=organisation, is_active=True, valid_from__lte=now, valid_until__gte=now,
        codes__is_active=True, codes__organisation=organisation,
    ).filter(Q(applicable_outlets=outlet) | Q(applicable_outlets__isnull=True)).annotate(
        used=Coalesce(Subquery(redeemed), 0),
    ).filter(Q(total_redemption_limit__isnull=True) | Q(total_redemption_limit__gt=F('used'))).exists()

def best_coupon(*, prepared, customer, baseline):
    if not baseline['lines'] or baseline['currency'] != 'INR':
        return None
    now = timezone.now()
    organisation, outlet = prepared.organisation, prepared.outlet
    campaigns = CouponMaster.objects.filter(organisation=organisation, recommend_in_pos=True,
        is_active=True, valid_from__lte=now, valid_until__gte=now,
        minimum_bill_amount__lte=baseline['subtotal']).annotate(code_count=Count('codes')).filter(code_count=1)
    codes = list(CouponCodeMaster.objects.filter(
        organisation=organisation, coupon__organisation=organisation, coupon__in=campaigns, is_active=True,
    ).filter(Q(coupon__applicable_outlets=outlet) | Q(coupon__applicable_outlets__isnull=True)).select_related(
        "coupon",
    ).prefetch_related("coupon__applicable_outlets").order_by("coupon__valid_until", "pk")[:MAX_RECOMMENDED_CAMPAIGNS])
    first_order = first_order_eligible(organisation, customer) if any(row.coupon.first_order_only for row in codes) else None
    best = None
    for row in codes:
        try:
            result = price_quote(prepared, customer=customer, code=row.code,
                                 first_order=first_order, preview_candidate=row)
        except ValidationError:
            continue
        savings = baseline['total'] - result['total']
        if savings > 0 and (best is None or savings > best['savings']):
            # Rank on total savings, but label the coupon with its face value.
            best = {'code': row.code, 'name': row.coupon.name, 'savings': savings,
                    'discount': result['discount']}
    return best
