
from datetime import datetime, time, timedelta

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, render, redirect
from django.utils import timezone

from .models import LicenseUsage, OrderMaster, OrganisationMaster
from .email_identity import check_organisation_email, normalize_login_email


class BusinessProfileForm(forms.ModelForm):
    """Shared by the owner settings page and both platform admin editors."""

    category_widget = forms.Select(attrs={"class": "form-select"})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        saved = self.instance.business_category
        choices = [("", "Select a category")] + [(c, c) for c in OrganisationMaster.BUSINESS_CATEGORIES]
        if saved and saved not in OrganisationMaster.BUSINESS_CATEGORIES:
            # Permit only this record's old value, never arbitrary new text.
            choices.append((saved, f"{saved} (existing)"))
        self.fields["business_category"] = forms.ChoiceField(
            choices=choices, required=False, widget=self.category_widget,
        )

    def clean_business_category(self):
        value = self.cleaned_data["business_category"]
        if value == self.instance.business_category:
            return value
        return OrganisationMaster.category_value(value)

    def clean_email(self):
        raw = self.cleaned_data["email"]
        if not raw or raw == self.instance.email:
            return raw
        email = normalize_login_email(raw)
        if not email:
            raise forms.ValidationError("Enter a valid business email.")
        if email != normalize_login_email(self.instance.email):
            check_organisation_email(email, self.instance.pk)
        return email


class OrganisationSettingsForm(BusinessProfileForm):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Disabled fields ignore posted values, so tampered requests change nothing.
        self.fields["business_category"].disabled = True
        self.fields["email"].disabled = True
        self.fields["business_category"].widget.attrs["class"] = "outlet-code-display"
        # Older organisations without a number can still add one.
        self.fields["phone_number"].disabled = bool(self.instance.phone_number)
        if self.fields["phone_number"].disabled:
            self.fields["phone_number"].widget.attrs["class"] = "outlet-code-display"

    class Meta:
        model = OrganisationMaster

        fields = [
            "name",
            "business_category",
            "phone_number",
            "email",
            "website",
            "address",
        ]

        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter organisation name",
            }),
            "phone_number": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter contact number",
            }),
            "email": forms.EmailInput(attrs={
                "class": "outlet-code-display",
                "placeholder": "Enter email address",
                "aria-describedby": "business-email-help",
            }),
            "website": forms.URLInput(attrs={
                "class": "form-control",
                "placeholder": "https://example.com",
            }),
            "address": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Enter organisation address",
            }),
        }


def organisation_limits(subscription, active_outlets, usage=None):
    """Read only the issued limits and the counters used for this organisation."""
    if not subscription:
        return ()
    grant = subscription.license
    org_id = subscription.organisation_id
    today = timezone.localdate()
    if grant.daily_orders or grant.daily_users:
        if usage is None or usage.organisation_id != org_id or usage.day != today:
            usage = LicenseUsage.objects.filter(organisation_id=org_id, day=today).first()
    users = len(usage.users) if usage and grant.daily_users else 0
    if grant.daily_orders:
        orders = usage.orders if usage else 0
    else:
        # Unlimited checkouts skip the quota counter. Use the existing
        # organisation/status/completed_at index only on the settings page.
        start = timezone.make_aware(datetime.combine(today, time.min))
        orders = OrderMaster.objects.filter(
            organisation_id=org_id, status=OrderMaster.Status.COMPLETED,
            completed_at__gte=start, completed_at__lt=start + timedelta(days=1),
        ).count()

    def metric(label, used, limit):
        return {"label": label, "used": used, "limit": limit,
                "remaining": max(0, limit - used) if limit else None}

    return (
        metric("Active outlets", active_outlets, grant.max_outlets),
        metric("Unique users today", users if grant.daily_users else None, grant.daily_users),
        metric("Completed orders today", orders, grant.daily_orders),
    )


def organisation_settings_page(request):

    membership = request.workspace_membership
    organisation = request.workspace_organisation

    # Only the organisation Owner can access these settings.
    if membership.role.code != "owner":
        return HttpResponseForbidden(
            "Only the organisation owner can access organisation settings."
        )

    if request.method == "POST":
        with transaction.atomic():
            organisation = get_object_or_404(
                OrganisationMaster.objects.select_for_update(),
                pk=organisation.pk, is_active=True,
            )
            form = OrganisationSettingsForm(request.POST, instance=organisation)
            if form.is_valid():
                profile = form.save(commit=False)
                if form.changed_data:
                    profile.save(update_fields=form.changed_data)
                messages.success(request, "Organisation settings updated successfully.")
                return redirect("main:organisation-settings")

        messages.error(request, "Please correct the highlighted fields and try again.")

    else:
        form = OrganisationSettingsForm(instance=organisation)

    context = {
        "form": form,
        "organisation": organisation,
        "membership": membership,
        "is_owner": True,
        # The owner sees all active outlets. The header reuses this queryset.
        "limits": organisation_limits(request.workspace_subscription, len(request.workspace_outlets),
                                      getattr(request, "plan_usage", None)),
        "plan_end": request.workspace_subscription.ends_at,
    }

    return render(
        request,
        "main/Organisation-settings.html",
        context,
    )
