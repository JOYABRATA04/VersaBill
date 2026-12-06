"""Customer directory sharing the POS customer identity and workspace scope."""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo
from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from .csv_exports import MAX_EXPORT_ROWS, export_limit_response, stream_csv
from .access_control import workspace_required, has_permission
from .models import CustomerMaster, OrderMaster
from .pos_drafts import normalize_phone

ZERO = Decimal('0')
TZ = ZoneInfo('Asia/Kolkata')

class CustomerForm(forms.ModelForm):
    class Meta:
        model = CustomerMaster
        fields = ('phone_number', 'name', 'email', 'gstin', 'address')
        widgets = {name: forms.TextInput(attrs={'class':'form-control'}) for name in ('phone_number','name','email','gstin')}
        widgets['address'] = forms.Textarea(attrs={'class':'form-control','rows':2})

    phone_number = forms.CharField(max_length=40, widget=forms.TextInput(attrs={"class":"form-control", "type":"tel", "autocomplete":"tel"}))

    def clean_phone_number(self):
        return normalize_phone(self.cleaned_data['phone_number'])

    def clean_gstin(self):
        value = self.cleaned_data['gstin'].strip().upper()
        if value and not re.fullmatch(r'[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]', value):
            raise ValidationError('Enter a valid GSTIN format.')
        return value

    def clean_address(self):
        value = self.cleaned_data['address']
        if len(value) > 2000:
            raise ValidationError('Address must be at most 2,000 characters.')
        return value


def scoped_orders(request):
    all_outlets = request.workspace_organisation_scope and request.workspace_membership.role.code == 'owner'
    ids = request.workspace_outlets.values_list('pk', flat=True) if all_outlets else [request.workspace_outlet.pk]
    return OrderMaster.objects.filter(organisation=request.workspace_organisation, outlet_id__in=ids, status=OrderMaster.Status.COMPLETED, completed_at__isnull=False)


def segment(visits):
    return 'Registered' if not visits else 'New' if visits == 1 else 'Returning' if visits < 5 else 'Regular'


def money_rows(qs):
    return list(qs.order_by().values('currency').annotate(amount=Sum('total')).order_by('currency'))


def enrich(rows, paid):
    rows = list(rows)
    grouped = {}
    for entry in paid.filter(customer_id__in=[c.pk for c in rows]).order_by().values('customer_id','currency').annotate(amount=Sum('total')):
        grouped.setdefault(entry['customer_id'], []).append(entry)
    for c in rows:
        c.segment = segment(c.visits)
        c.spend = sorted(grouped.get(c.pk, []), key=lambda r:r['currency'])
        c.display_id = f'CUS-{c.pk:04d}'
    return rows


def csv_safe(value):
    value = str(value or '')
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t','\r','\n')) else value


@never_cache
@workspace_required(permission='customers.view', allow_organisation_scope=True)
@require_http_methods(['GET','POST'])
def customers(request):
    org = request.workspace_organisation
    # Customer identities are organisation-wide, financial records are outlet-scoped.
    directory = CustomerMaster.objects.filter(organisation=org, is_active=True)
    paid = scoped_orders(request)
    can_manage = has_permission(request.workspace_membership, 'customers.manage')
    form = None
    for key, value in [('customer_id', request.POST.get('customer_id')), ('customer', request.GET.get('customer')), ('edit', request.GET.get('edit'))]:
        if value and not re.fullmatch(r'[1-9][0-9]{0,18}', value):
            return HttpResponse('Invalid customer ID.', status=400)
    editing = None
    if request.method == 'POST':
        if not can_manage:
            return HttpResponseForbidden('Customer management permission required.')
        # Editing shared identity affects all outlets; reserve it for organisation owner/admin.
        customer_id = request.POST.get('customer_id', '')
        if customer_id:
            if request.workspace_membership.role.code not in ('owner','admin'):
                return HttpResponseForbidden('Only organisation owners and administrators can edit shared profiles.')
            editing = get_object_or_404(directory, pk=customer_id)
        form = CustomerForm(request.POST, instance=editing)
        if form.is_valid():
            try:
                with transaction.atomic():
                    customer = form.save(commit=False)
                    customer.organisation = org
                    if CustomerMaster.objects.filter(organisation=org, phone_number=customer.phone_number).exclude(pk=customer.pk).exists():
                        raise IntegrityError('Duplicate customer phone')
                    customer.save()
                return redirect('main:customers')
            except IntegrityError:
                form.add_error('phone_number', 'This mobile number is already registered in your organisation.')
    query = request.GET.get('q','').strip()[:180]
    rows = directory.annotate(visits=Count('orders', filter=Q(orders__in=paid)))
    if query:
        condition = Q(name__icontains=query)|Q(phone_number__icontains=query)|Q(email__icontains=query)
        match = re.fullmatch(r'(?:CUS-)?([0-9]{1,18})', query, re.I)
        if match:
            condition |= Q(pk=int(match.group(1)))
        rows = rows.filter(condition)
    rows = rows.order_by('-created_at','-pk')
    if request.GET.get('export') == '1':
        if not can_manage or request.workspace_membership.role.code not in ('owner', 'admin'):
            return HttpResponseForbidden('Customer export permission required.')
        count = rows.order_by().values("pk")[:MAX_EXPORT_ROWS + 1].count()
        if count > MAX_EXPORT_ROWS:
            return export_limit_response()

        def csv_rows():
            for start in range(0, count, 500):
                for customer in enrich(rows[start:start + 500], paid):
                    yield [
                        csv_safe(customer.display_id), csv_safe(customer.name), csv_safe(customer.phone_number),
                        csv_safe(customer.email), customer.visits,
                        '; '.join(f"{row['currency']} {row['amount']:.2f}" for row in customer.spend),
                        customer.segment,
                    ]

        return stream_csv(
            "customers.csv", ['Customer ID','Name','Phone','Email','Purchases','Spend by currency','Segment'],
            csv_rows(),
        )
    total = directory.count()
    month = timezone.now().astimezone(TZ).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    new_count = directory.filter(created_at__gte=month).count()
    registered_paid = paid.filter(customer_id__in=directory.values('pk'))
    buyers = registered_paid.order_by().values('customer_id').distinct().count()
    returning = registered_paid.order_by().values('customer_id').annotate(n=Count('pk')).filter(n__gte=2).count()
    averages = money_rows(registered_paid)
    for r in averages:
        n = registered_paid.filter(currency=r['currency']).order_by().values('customer_id').distinct().count()
        r['amount'] = r['amount'] / n if n else ZERO
    detail = None
    history = None
    if request.GET.get('customer'):
        detail = get_object_or_404(directory, pk=request.GET['customer'])
        history = Paginator(paid.filter(customer=detail).select_related('outlet').order_by('-completed_at','-pk'),20).get_page(request.GET.get('history_page'))
        detail.visits = history.paginator.count
        detail.spend = money_rows(paid.filter(customer=detail))
        detail.segment = segment(detail.visits)
        detail.display_id = f'CUS-{detail.pk:04d}'
    can_edit = can_manage and request.workspace_membership.role.code in ('owner','admin')
    if form is None:
        if request.GET.get('edit'):
            if not can_edit:
                return HttpResponseForbidden('Customer edit permission required.')
            editing = get_object_or_404(directory, pk=request.GET['edit'])
            form = CustomerForm(instance=editing)
        else:
            form = CustomerForm()
    page = Paginator(rows,25).get_page(request.GET.get('page'))
    page.object_list = enrich(page.object_list,paid)
    return render(request,'main/customers.html', {'page_name':'customers','page':page,'q':query,'total':total,'new_count':new_count,'buyers':buyers,'returning':returning,'return_rate':round(returning*100/buyers,1) if buyers else 0,'averages':averages,'form':form,'editing':editing,'show_form':request.method=='POST' or bool(request.GET.get('edit')) or request.GET.get('add')=='1','can_manage':can_manage,'can_edit':can_edit,'detail':detail,'history':history})
