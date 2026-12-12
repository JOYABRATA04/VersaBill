"""Suggest only explicitly public, single-code campaigns; never redeem on preview."""
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.utils import timezone
from ..models import CouponMaster, CouponCodeMaster
from .pricing import first_order_eligible, price_quote

MAX_RECOMMENDED_CAMPAIGNS = 5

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
            best = {'code':row.code, 'name':row.coupon.name, 'savings':savings}
    return best
