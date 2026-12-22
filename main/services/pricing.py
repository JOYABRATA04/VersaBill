"""Authoritative read-only POS quotation. No payment, stock or coupon writes."""
import re
import hashlib
import json
from dataclasses import dataclass
from django.core.serializers.json import DjangoJSONEncoder
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
from django.core.exceptions import ValidationError
from django.db.models import OuterRef, Subquery, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from ..coupon_management import validate_coupon
from ..models import (MenuItemMaster, MenuItemOutletPriceMaster, HsnSacTaxRateMaster,
    OrganisationGSTSettingsMaster, GSTRegistrationMaster,
    OutletSettingsMaster,
    CustomerMaster, OrderMaster, OrganisationMaster, OutletMaster)

CENT = Decimal('0.01')
ZERO = Decimal('0.00')
HUNDRED = Decimal('100')
MODES = {'Walk-in': 'walk_in', 'Dine in': 'dine_in', 'Takeaway': 'takeaway', 'Delivery': 'delivery'}
_CHECK_FIRST_ORDER = object()


def money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def catalogue(organisation, outlet):
    override = MenuItemOutletPriceMaster.objects.filter(item=OuterRef('pk'), outlet=outlet).order_by()
    return MenuItemMaster.objects.filter(organisation=organisation, is_active=True,
        category__organisation=organisation, category__is_active=True).select_related(
        'category', 'hsn_sac_tax_rate__hsn_sac').annotate(
        pos_price=Coalesce(Subquery(override.values('selling_price')[:1]), 'selling_price'))


def billing_config(organisation, outlet, *, modes=True):
    """One fresh scoped read, including when checkout re-quotes under its lock."""
    fields = ['store_settings__currency', 'organisation__gst_settings__enable_gst_billing',
              'organisation__gst_settings__default_billing_mode', 'organisation__gst_settings__price_mode']
    if modes:
        fields.extend(prefix + 'pos_settings__enable_' + mode
                      for prefix in ('', 'organisation__') for mode in ('dine_in', 'takeaway', 'delivery'))
    row = OutletMaster.objects.filter(pk=outlet.pk, organisation=organisation, is_active=True,
                                      organisation__is_active=True).values(*fields).first()
    if row is None:
        raise ValidationError('Invalid outlet.')
    gst = bool(row['organisation__gst_settings__enable_gst_billing'] and
               row['organisation__gst_settings__default_billing_mode'] == OrganisationGSTSettingsMaster.MODE_GST)
    inclusive = gst and row['organisation__gst_settings__price_mode'] == OrganisationGSTSettingsMaster.PRICE_INCLUSIVE
    allowed = ['walk_in']
    if modes:
        for mode in ('dine_in', 'takeaway', 'delivery'):
            key = 'pos_settings__enable_' + mode
            local, base = row[key], row['organisation__' + key]
            # A missing parent inherits the original dine-in/takeaway defaults.
            # Delivery always requires explicit organisation approval.
            if mode == 'delivery':
                enabled = base and local is not False
            else:
                enabled = base is not False if local is None else local
            if enabled:
                allowed.append(mode)
    return row['store_settings__currency'] or 'INR', allowed, gst, inclusive


def allowed_modes(organisation, outlet):
    return billing_config(organisation, outlet)[1]


def currency_for(outlet):
    return OutletSettingsMaster.objects.filter(outlet=outlet).values_list('currency', flat=True).first() or 'INR'


def parse_cart(entries):
    if not isinstance(entries, list) or len(entries) > 200:
        raise ValidationError('Invalid cart: maximum 200 lines.')
    result = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValidationError('Invalid cart line.')
        raw_id = entry.get('id')
        raw_qty = entry.get('quantity')
        if isinstance(raw_id, bool) or not re.fullmatch(r'[1-9][0-9]{0,18}', str(raw_id)):
            raise ValidationError('Invalid item ID.')
        item_id = int(raw_id)
        if item_id > 9223372036854775807 or item_id in result:
            raise ValidationError('Invalid or duplicate item ID.')
        if isinstance(raw_qty, bool) or not re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,3})?', str(raw_qty)):
            raise ValidationError('Quantity must have at most three decimal places.')
        qty = Decimal(str(raw_qty))
        if not ZERO < qty <= Decimal('10000'):
            raise ValidationError('Quantity must be between 0.001 and 10000.')
        result[item_id] = qty
    return result


def allocate_discount(amounts, discount):
    """Allocate exact cents using largest remainders; never exceed line value."""
    total = sum(amounts.values(), ZERO)
    if discount < ZERO or discount > total:
        raise ValidationError('Coupon discount exceeds eligible item value.')
    if not total:
        return {key: ZERO for key in amounts}
    exact = {key: discount * amount / total for key, amount in amounts.items()}
    shares = {key: value.quantize(CENT, rounding=ROUND_DOWN) for key, value in exact.items()}
    remaining = int((discount - sum(shares.values(), ZERO)) / CENT)
    for key in sorted(exact, key=lambda k: (-(exact[k] - shares[k]), k)):
        if remaining and shares[key] + CENT <= amounts[key]:
            shares[key] += CENT
            remaining -= 1
    if remaining:
        raise ValidationError('Could not allocate coupon discount.')
    return shares


def tax_breakdown(amount, gst_rate, cess_rate, inclusive):
    combined = gst_rate + cess_rate
    if inclusive and combined:
        taxable = money(amount * HUNDRED / (HUNDRED + combined))
        tax = amount - taxable
        gst = money(tax * gst_rate / combined)
        cess = tax - gst
    else:
        taxable = amount
        gst = money(taxable * gst_rate / HUNDRED)
        cess = money(taxable * cess_rate / HUNDRED)
    return taxable, gst, cess, taxable + gst + cess


def first_order_eligible(organisation, phone):
    if not phone:
        return None
    customer = CustomerMaster.objects.filter(organisation=organisation, phone_number=phone, is_active=True).first()
    if not customer:
        return None
    return not OrderMaster.objects.filter(organisation=organisation, customer=customer, status=OrderMaster.Status.COMPLETED).exists()


def quote_fingerprint(result):
    return hashlib.sha256(json.dumps(result, cls=DjangoJSONEncoder, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class PreparedQuote:
    """Server-side pricing inputs shared only within the current request."""

    organisation: OrganisationMaster
    outlet: OutletMaster
    mode: str
    quantities: dict
    items: list
    amounts: dict
    subtotal: Decimal
    currency: str
    gst_on: bool
    inclusive: bool
    registration: GSTRegistrationMaster | None
    rates: dict


def gst_billing_active(settings):
    return bool(settings and settings.enable_gst_billing and settings.default_billing_mode == settings.MODE_GST)


def current_gst_rates():
    today = timezone.localdate()
    return HsnSacTaxRateMaster.objects.filter(
        is_active=True, hsn_sac__is_active=True, effective_from__lte=today,
    ).filter(Q(effective_until__isnull=True) | Q(effective_until__gte=today)).select_related("hsn_sac")


def resolve_item_rates(items, *, strict=True):
    keys = {item.hsn_sac_tax_rate.hsn_sac_id for item in items
            if item.apply_gst and item.hsn_sac_tax_rate_id}
    rates = {}
    for rate in current_gst_rates().filter(hsn_sac_id__in=keys).order_by():
        if rate.hsn_sac_id in rates:
            if strict:
                raise ValidationError('Overlapping current GST rates require administrator review.')
            rates[rate.hsn_sac_id] = None
        else:
            rates[rate.hsn_sac_id] = rate
    return rates


def prepare_quote(*, organisation, outlet, entries, mode='walk_in', parsed_cart=None):
    if outlet.organisation_id != organisation.pk or not outlet.is_active:
        raise ValidationError('Invalid outlet.')
    currency, modes, gst_on, inclusive = billing_config(organisation, outlet, modes=mode != 'walk_in')
    if mode not in modes:
        if mode == 'delivery':
            raise ValidationError('Delivery is disabled for this outlet. Reload POS or choose another order type.')
        raise ValidationError('Order mode is not enabled for this outlet.')
    quantities = parse_cart(entries) if parsed_cart is None else parsed_cart
    products = catalogue(organisation, outlet).select_related(None).filter(pk__in=quantities).order_by('pk')
    fields = ['name', 'stock_unit', 'packaging_charge', 'track_inventory']
    if gst_on:
        products = products.select_related('hsn_sac_tax_rate')
        fields.extend(('apply_gst', 'hsn_sac_tax_rate__hsn_sac_id'))
    items = list(products.only(*fields))
    if len(items) != len(quantities):
        raise ValidationError('A cart item is no longer available.')
    for item in items:
        if item.stock_unit in ('unit', 'piece') and quantities[item.pk] % 1:
            raise ValidationError(f'{item.name} requires a whole-number quantity.')
    registration = None
    if gst_on and items:
        registration = GSTRegistrationMaster.objects.filter(
            pk=outlet.default_gst_registration_id, organisation=organisation,
            status=GSTRegistrationMaster.STATUS_ACTIVE, outlet_assignments__organisation=organisation,
            outlet_assignments__outlet=outlet, outlet_assignments__is_active=True,
        ).first()
        if not registration:
            raise ValidationError('Configure an active default GST registration for this outlet.')
        if registration.registration_type != GSTRegistrationMaster.TYPE_REGULAR:
            raise ValidationError('Composition GST billing requires a separate bill-of-supply workflow.')
        if currency != 'INR':
            raise ValidationError('GST quotations currently support INR only.')
    amounts = {item.pk: money(item.pos_price * quantities[item.pk]) for item in items}
    rates = resolve_item_rates(items) if gst_on else {}
    return PreparedQuote(organisation, outlet, mode, quantities, items, amounts, sum(amounts.values(), ZERO),
        currency, gst_on, inclusive, registration, rates)


def price_quote(prepared, *, code='', customer='', first_order=_CHECK_FIRST_ORDER, preview_candidate=None):
    items, amounts = prepared.items, prepared.amounts
    mode, currency, gst_on, inclusive = prepared.mode, prepared.currency, prepared.gst_on, prepared.inclusive
    shares = {}
    discount = ZERO
    if code:
        if currency != 'INR':
            raise ValidationError('Coupons currently support INR only.')
        # Existing coupon helper expects extended item amounts; send rounded line
        # values as quantity=1 so fractional quantity rounding agrees with quote.
        cart = [{'item_id': i.pk, 'quantity': '1', 'unit_price': amounts[i.pk]} for i in items]
        # First-order eligibility uses completed VersaBill orders for a known customer.
        # Imported/legacy history must be reconciled before promoting first-order offers.
        if first_order is _CHECK_FIRST_ORDER:
            first_order = first_order_eligible(prepared.organisation, customer)
        result = validate_coupon(organisation=prepared.organisation, outlet=prepared.outlet, code=code,
            bill_subtotal=prepared.subtotal, cart_items=cart, customer_reference=customer,
            is_first_order=first_order, preview_candidate=preview_candidate)
        discount = result['discount_amount']
        eligible = result['eligible_item_ids']
        eligible_amounts = amounts if eligible is None else {k: amounts[k] for k in eligible}
        if sum(eligible_amounts.values(), ZERO) != result['eligible_subtotal']:
            raise ValidationError('Coupon eligibility changed. Recalculate the bill.')
        shares = allocate_discount(eligible_amounts, discount)
    lines = []
    for item in items:
        quantity = prepared.quantities[item.pk]
        share = shares.get(item.pk, ZERO)

        packaging = ZERO
        if mode in ("takeaway", "delivery"):
            charge = item.packaging_charge or ZERO
            packaging = money(charge * quantity)

        rate = None
        if gst_on and item.apply_gst:
            rate = prepared.rates.get(item.hsn_sac_tax_rate.hsn_sac_id) if item.hsn_sac_tax_rate_id else None
            if rate is None:
                raise ValidationError(f'No current tax rate for {item.name}.')
        gst_rate = rate.gst_rate if rate else ZERO
        cess_rate = rate.cess_rate if rate else ZERO
        # Preview assumption: packaging is ancillary to the item and follows its
        # tax rate/price mode. Independent packaging supply needs a separate rule.
        # Discount only eligible merchandise. Taxes are rounded per line, after
        # allocation, so item-specific GST and cess rates are never averaged.
        discounted_amount = amounts[item.pk] - share
        taxable, gst, cess, total = tax_breakdown(
            discounted_amount + packaging, gst_rate, cess_rate, inclusive,
        )
        lines.append({'item_id': item.pk, 'item_name': item.name, 'quantity': quantity,
            'stock_unit': item.stock_unit, 'unit_price': item.pos_price, 'subtotal': amounts[item.pk],
            'packaging': packaging, 'discount': share, 'hsn_sac_code': rate.hsn_sac.code if rate else '',
            'tax_treatment': rate.tax_treatment if rate else '', 'gst_rate': gst_rate, 'cess_rate': cess_rate,
            'taxable_value': taxable, 'gst_amount': gst, 'cess_amount': cess, 'total': total})
    totals = {key: sum((line[key] for line in lines), ZERO) for key in ('subtotal', 'packaging', 'discount', 'gst_amount', 'cess_amount', 'total', 'taxable_value')}
    tax = totals['gst_amount'] + totals['cess_amount']
    if code:
        net = prepared.subtotal - discount + totals['packaging']
        if (totals['discount'] != discount or totals['total'] != net + (ZERO if inclusive else tax)
                or totals['taxable_value'] + tax != totals['total']):
            raise ValidationError('Coupon totals do not reconcile. Recalculate the bill.')
    return {**totals, 'tax': tax, 'inclusive': inclusive,
        'billing_mode': 'gst' if gst_on else 'non_gst', 'currency': currency, 'mode': mode,
        'outlet_id': prepared.outlet.pk,
        'gst_registration_id': prepared.registration.pk if prepared.registration else None, 'lines': lines}


def quote_cart(*, organisation, outlet, entries, code='', customer='', mode='walk_in', parsed_cart=None):
    prepared = prepare_quote(organisation=organisation, outlet=outlet, entries=entries, mode=mode, parsed_cart=parsed_cart)
    return price_quote(prepared, code=code, customer=customer)
