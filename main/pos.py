"""POS page and server-authoritative quotation API."""
import json
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Case, When, Value, IntegerField, OuterRef, Subquery
from django.core.paginator import Paginator
from django.views.decorators.http import require_GET
from .access_control import has_permission
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.cache import never_cache
from .access_control import order_limit_reached, plan_denied, workspace_required
from .models import MenuCategoryMaster, OrganisationPaymentTypeMaster, MenuItemMaster, InventoryStockBalanceMaster
from .services.restaurant import enabled as restaurant_enabled, uses_dining_tables
from .services.stock import check_stock
from .services.coupon_recommendation import best_coupon, has_active_coupons
from .payment_confirmation import checkout_payment_types
from .pos_invoices import outlet_print_settings
from .services.pricing import catalogue, prepare_quote, price_quote, billing_config, MODES, quote_fingerprint


@never_cache
@ensure_csrf_cookie
def pos_page(request):
    organisation = request.workspace_organisation
    outlet = request.workspace_outlet
    items = catalogue(organisation, outlet)
    categories = MenuCategoryMaster.objects.filter(organisation=organisation, is_active=True,
        items__in=items).distinct()
    currency, modes, _, _ = billing_config(organisation, outlet)
    has_dine_in = 'dine_in' in modes
    kitchen_enabled = restaurant_enabled(organisation) or request.workspace_subscription.status == "trial"
    return render(request, 'main/pos.html', {
        'pos_uses_tables': has_dine_in and uses_dining_tables(organisation, outlet),
        'page_name': 'pos', 'pos_categories': categories,
        'pos_can_manage_items': has_permission(request.workspace_membership, 'products.manage'),
        'pos_kitchen_enabled': kitchen_enabled,
        'pos_default_layout': 'grid' if has_dine_in and kitchen_enabled else 'list',
        'pos_outlet': outlet, 'pos_currency': currency,
        'pos_has_offers': has_active_coupons(organisation, outlet, currency),
        # Embedded so the first screen of items needs no second request.
        'pos_initial_products': product_page(product_queryset(organisation, outlet)
            .order_by('display_order', 'name', 'pk')),
        'pos_modes': modes,
        'pos_print': outlet_print_settings(organisation.pk, outlet.pk),
        'payment_types': checkout_payment_types(organisation),
    })


@never_cache
@workspace_required(permission='pos.use', require_outlet=True, api=True)
@require_POST
def quote(request):
    try:
        if len(request.body) > 65536:
            raise ValidationError('Cart request is too large.')
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValidationError('Invalid cart request.')
        outlet = request.workspace_outlet
        # Required: rejects stale tabs after the workspace switches outlets.
        if str(data.get('outlet_id', '')) != str(outlet.pk):
            return JsonResponse({'ok': False, 'error': 'Outlet changed. Reload the POS before continuing.'}, status=409)
        code, customer = data.get('code', ''), data.get('customer', '')
        mode = data.get('mode', 'walk_in')
        if not isinstance(code, str) or len(code) > 24 or not isinstance(customer, str) or len(customer) > 40 or not isinstance(mode, str):
            raise ValidationError('Invalid coupon, customer or order mode.')
        if MODES.get(mode, mode) == "dine_in" and not request.workspace_license.tables:
            return plan_denied(request, "tables")
        if data.get("items") and order_limit_reached(request):
            return plan_denied(request, "daily_orders")
        code, customer = code.strip(), customer.strip()
        prepared = prepare_quote(organisation=request.workspace_organisation, outlet=outlet,
            entries=data.get('items', []), mode=MODES.get(mode, mode))
        result = price_quote(prepared, code=code, customer=customer)
        # Warn before taking payment, not only at invoice creation.
        invoice_error = ''
        if result['billing_mode']=='gst' and result['lines']:
            from .models import CustomerMaster
            from .pos_invoices import validate_scope
            from types import SimpleNamespace
            registration = prepared.registration
            person=CustomerMaster.objects.filter(organisation=request.workspace_organisation,phone_number=customer,is_active=True).first() if customer else None
            candidate=SimpleNamespace(billing_mode='gst',mode=result['mode'],currency=result['currency'],total=result['total'],seller_snapshot={'gstin':registration.gstin,'registered_address':registration.registered_address},customer_snapshot={'gstin':person.gstin,'name':person.name,'address':person.address} if person else {})
            try:
                validate_scope(candidate,True)
                if any(not line['hsn_sac_code'] or line['tax_treatment']!='taxable' for line in result['lines']):
                    raise ValidationError('Only taxable classified items are supported for GST invoicing in this release.')
            except ValidationError as exc:
                invoice_error='; '.join(exc.messages)
        stock_error = ''
        try:
            check_stock(request.workspace_organisation, outlet, result['lines'], data.get('id') or None)
        except ValidationError as exc:
            stock_error = '; '.join(exc.messages)
        recommendation = None
        offers = has_active_coupons(request.workspace_organisation, outlet, result['currency'])
        if offers and not code and not stock_error:
            recommendation = best_coupon(prepared=prepared, customer=customer, baseline=result)
        fingerprint = quote_fingerprint(result)
        if data.get('compact') is True:
            # The counter displays totals and unit prices. Checkout still uses the
            # fingerprint of the full server quote, including every priced field.
            quote_fields = ('subtotal', 'discount', 'taxable_value', 'tax', 'total', 'packaging', 'billing_mode', 'inclusive', 'mode')
            payload = {field: result[field] for field in quote_fields}
            payload['lines'] = [
                {'item_id': line['item_id'], 'unit_price': line['unit_price']}
                for line in result['lines']
            ]
        else:
            payload = result
        return JsonResponse({'ok': True, **payload, 'quote_fingerprint': fingerprint,
            'invoice_error': invoice_error, 'stock_error': stock_error, 'recommendation': recommendation,
            'offers': offers})
    except (ValueError, TypeError, KeyError, OverflowError):
        return JsonResponse({'ok': False, 'error': 'Invalid cart request.'}, status=400)
    except ValidationError as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages)}, status=400)


@never_cache
@workspace_required(permission='pos.use', require_outlet=True)
@require_GET
def products(request):
    org, outlet = request.workspace_organisation, request.workspace_outlet
    if request.GET.get('outlet_id') != str(outlet.pk):
        return JsonResponse({'ok': False, 'error': 'Outlet changed. Reload POS.'}, status=409)
    q = request.GET.get('q', '').strip()[:180]
    scan = request.GET.get('scan') == '1'
    qs = product_queryset(org, outlet)
    category = request.GET.get('category', 'all')
    if scan:
        if not q or len(q) > 64:
            return JsonResponse({'ok': False, 'error': 'Enter a valid barcode or SKU.'}, status=400)
        # Barcode takes precedence over SKU; exact match only, across categories.
        matches = list(qs.filter(barcode__iexact=q)[:2])
        if not matches:
            matches = list(qs.filter(sku__iexact=q)[:2])
        if len(matches) != 1:
            return JsonResponse({'ok': False, 'error': 'No unique active product matches this code.'}, status=404)
        return JsonResponse({'ok': True, 'items': [product_data(matches[0])], 'has_next': False, 'count': 1})
    if category != 'all':
        if not category.isascii() or not category.isdigit() or len(category) > 18:
            return JsonResponse({'ok': False, 'error': 'Invalid category.'}, status=400)
        qs = qs.filter(category_id=int(category))
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(category__name__icontains=q) | Q(sku__icontains=q) | Q(barcode__icontains=q))
        qs = qs.annotate(search_rank=Case(When(barcode__iexact=q, then=Value(0)), When(sku__iexact=q, then=Value(1)), When(name__istartswith=q, then=Value(2)), default=Value(3), output_field=IntegerField())).order_by('search_rank', 'display_order', 'name', 'pk')
    else:
        qs = qs.order_by('display_order', 'name', 'pk')
    return JsonResponse(product_page(qs, request.GET.get('page', '1')))


def product_queryset(org, outlet):
    balances = InventoryStockBalanceMaster.objects.filter(outlet_id=outlet.pk, item_id=OuterRef('pk')).order_by()
    # Project only the catalogue payload. Avoid building two model objects
    # per card or lazily loading deferred fields while serialising the page.
    return catalogue(org, outlet).values(
        'pk', 'name', 'category_id', 'category__name', 'pos_price', 'image_url',
        'sku', 'barcode', 'stock_unit', 'track_inventory',
    ).annotate(stock_qty=Subquery(balances.values('quantity_on_hand')[:1]),
               reorder=Subquery(balances.values('reorder_level')[:1]))


def product_page(qs, number=1):
    size = 48
    if str(number) == '1':
        # Small menus need no count. Keep exact counts for larger catalogues.
        rows = list(qs[:size + 1])
        more = len(rows) > size
        return {'ok': True, 'items': [product_data(item) for item in rows[:size]], 'has_next': more,
                'page': 1, 'count': qs.count() if more else len(rows)}
    page = Paginator(qs, size).get_page(number)
    return {'ok': True, 'items': [product_data(item) for item in page], 'has_next': page.has_next(),
            'page': page.number, 'count': page.paginator.count}


def product_data(item):
    stock, reorder = item['stock_qty'], item['reorder']
    return {
        'id': str(item['pk']), 'name': item['name'], 'category': str(item['category_id']),
        'category_name': item['category__name'], 'price': str(item['pos_price']), 'image': item['image_url'],
        'sku': item['sku'] or '', 'barcode': item['barcode'] or '', 'unit': item['stock_unit'],
        'tracked': item['track_inventory'], 'stock': str(stock) if stock is not None else None,
        'low_stock': stock is not None and reorder is not None and stock <= reorder,
    }


@workspace_required(permission='products.manage', require_outlet=True)
@require_POST
def product_identifiers(request):
    try:
        if not has_permission(request.workspace_membership, 'pos.use'):
            return JsonResponse({'ok': False, 'error': 'POS access required.'}, status=403)
        if len(request.body) > 4096:
            raise ValidationError('Request too large.')
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValidationError('Invalid request.')
        if str(data.get('outlet_id')) != str(request.workspace_outlet.pk):
            return JsonResponse({'ok': False, 'error': 'Outlet changed. Reload POS.'}, status=409)
        item_id = str(data.get('id', ''))
        if not item_id.isascii() or not item_id.isdigit() or len(item_id) > 18:
            raise ValidationError('Invalid item.')
        with transaction.atomic():
            item = MenuItemMaster.objects.select_for_update().filter(pk=int(item_id), organisation=request.workspace_organisation).first()
            if not item:
                return JsonResponse({'ok': False, 'error': 'Item not found.'}, status=404)
            for field in ('sku', 'barcode'):
                value = data.get(field, '')
                if not isinstance(value, str) or len(value) > 64:
                    raise ValidationError('Invalid identifier.')
                setattr(item, field, value.strip().upper() or None)
            item.full_clean()
            item.save(update_fields=['sku', 'barcode', 'updated_at'])
        return JsonResponse({'ok': True})
    except (ValueError, TypeError, ValidationError) as exc:
        return JsonResponse({'ok': False, 'error': '; '.join(exc.messages) if isinstance(exc, ValidationError) else 'Invalid request.'}, status=400)
    except IntegrityError:
        return JsonResponse({'ok': False, 'error': 'SKU or barcode already exists in this organisation.'}, status=409)
