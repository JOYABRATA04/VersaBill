"""Suggest only explicitly public, single-code campaigns; never redeem on preview."""
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.utils import timezone
from ..models import CouponMaster, CouponCodeMaster
from .pricing import quote_cart

MAX_RECOMMENDED_CAMPAIGNS = 5

def best_coupon(*, organisation, outlet, entries, customer, mode, baseline):
    if not baseline['lines'] or baseline['currency'] != 'INR':
        return None
    now = timezone.now()
    campaigns = CouponMaster.objects.filter(organisation=organisation, recommend_in_pos=True,
        is_active=True, valid_from__lte=now, valid_until__gte=now,
        minimum_bill_amount__lte=baseline['subtotal']).annotate(code_count=Count('codes')).filter(code_count=1)
    codes = CouponCodeMaster.objects.filter(
        organisation=organisation, coupon__in=campaigns, is_active=True,
    ).filter(Q(coupon__applicable_outlets=outlet) | Q(coupon__applicable_outlets__isnull=True)).select_related(
        "coupon",
    ).order_by("coupon__valid_until", "pk")[:MAX_RECOMMENDED_CAMPAIGNS]
    best = None
    for row in codes:
        try:
            result = quote_cart(organisation=organisation, outlet=outlet, entries=entries,
                customer=customer, mode=mode, code=row.code)
        except ValidationError:
            continue
        savings = baseline['total'] - result['total']
        if savings > 0 and (best is None or savings > best['savings']):
            best = {'code':row.code, 'name':row.coupon.name, 'savings':savings}
    return best
