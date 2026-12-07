
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import render, redirect

from .models import OrganisationMaster


class OrganisationSettingsForm(forms.ModelForm):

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
            "business_category": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter business category",
            }),
            "phone_number": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter contact number",
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-control",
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


def organisation_settings_page(request):

    membership = request.workspace_membership
    organisation = request.workspace_organisation

    # Only the organisation Owner can access these settings.
    if membership.role.code != "owner":
        return HttpResponseForbidden(
            "Only the organisation owner can access organisation settings."
        )

    if request.method == "POST":

        form = OrganisationSettingsForm(
            request.POST,
            instance=organisation,
        )

        if form.is_valid():

            with transaction.atomic():
                form.save()

            messages.success(
                request,
                "Organisation settings updated successfully."
            )

            return redirect("main:organisation-settings")

        messages.error(
            request,
            "Please correct the errors below."
        )

    else:
        form = OrganisationSettingsForm(instance=organisation)

    context = {
        "form": form,
        "organisation": organisation,
        "membership": membership,
        "is_owner": True,
    }

    return render(
        request,
        "main/Organisation-settings.html",
        context,
    )
