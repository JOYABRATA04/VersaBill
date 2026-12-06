
from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import render, redirect
from django.urls import reverse

from .models import OrganisationMaster, OutletMaster, OutletSettingsMaster, UserOutletAssignmentMaster


class OutletProfileForm(forms.ModelForm):
    class Meta:
        model = OutletMaster
        fields = [
            "name",
            "phone_number",
            "email",
            "website",
            "address",
        ]
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter outlet name",
            }),
            "phone_number": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter contact number",
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-control",
                "placeholder": "Enter email address",
            }),
            "website": forms.URLInput(attrs={
                "class": "form-control",
                "placeholder": "https://example.com",
            }),
            "address": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Enter outlet address",
            }),
        }


class OutletPreferencesForm(forms.ModelForm):
    class Meta:
        model = OutletSettingsMaster
        fields = [
            "display_name",
            "currency",
            "timezone",
            "date_format",
        ]
        widgets = {
            "display_name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter display name",
            }),
            "currency": forms.Select(attrs={
                "class": "form-select",
            }),
            "timezone": forms.TextInput(attrs={
                "class": "form-control",
            }),
            "date_format": forms.Select(attrs={
                "class": "form-select",
            }),
        }


class AddOutletForm(forms.ModelForm):
    class Meta:
        model = OutletMaster
        fields = [
            "name",
            "phone_number",
            "email",
            "website",
            "address",
        ]
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter outlet name",
            }),
            "phone_number": forms.TextInput(attrs={
                "class": "form-control",
                "placeholder": "Enter contact number",
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-control",
                "placeholder": "Enter email address",
            }),
            "website": forms.URLInput(attrs={
                "class": "form-control",
                "placeholder": "https://example.com",
            }),
            "address": forms.Textarea(attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Enter outlet address",
            }),
        }


def outlet_settings_page(request):
    membership = request.workspace_membership
    organisation = request.workspace_organisation
    outlet = request.workspace_outlet

    role_code = membership.role.code

    # Only Owner, Admin and Manager can manage outlet settings.
    if role_code not in ("owner", "admin", "manager"):
        return HttpResponseForbidden(
            "You do not have permission to access outlet settings."
        )

    # Ensure the selected outlet belongs to the active organisation.
    if not outlet or outlet.organisation_id != organisation.id:
        return HttpResponseForbidden("Invalid outlet selection.")

    # ---------------------------------------------------------
    # DELETE OUTLET - handled before any other form processing
    # ---------------------------------------------------------
    if request.method == "POST" and request.POST.get("action") == "delete_outlet":
        return delete_outlet(request, outlet)

    settings, _ = OutletSettingsMaster.objects.get_or_create(
        outlet=outlet,
    )

    # ---------------------------------------------------------
    # ADD OUTLET - Owner only
    # ---------------------------------------------------------
    if request.method == "POST" and request.POST.get("action") == "add_outlet":

        if role_code != "owner":
            return HttpResponseForbidden(
                "Only the organisation owner can add outlets."
            )

        add_form = AddOutletForm(request.POST)

        if add_form.is_valid():
            try:
                with transaction.atomic():
                    new_outlet = add_form.save(commit=False)
                    new_outlet.organisation = organisation
                    new_outlet.save()

                    OutletSettingsMaster.objects.create(
                        outlet=new_outlet,
                    )

                messages.success(
                    request,
                    f'"{new_outlet.name}" outlet created successfully.'
                )

                return redirect("main:store-settings")

            except Exception:
                messages.error(
                    request,
                    "Unable to create the outlet. Please try again."
                )

        else:
            messages.error(
                request,
                "Please correct the outlet details and try again."
            )

    else:
        add_form = AddOutletForm()

    # ---------------------------------------------------------
    # UPDATE SELECTED OUTLET SETTINGS
    # ---------------------------------------------------------
    if request.method == "POST" and request.POST.get("action") == "save_settings":

        profile_form = OutletProfileForm(
            request.POST,
            instance=outlet,
        )

        preferences_form = OutletPreferencesForm(
            request.POST,
            instance=settings,
        )

        if profile_form.is_valid() and preferences_form.is_valid():

            with transaction.atomic():
                updated_outlet = profile_form.save()
                preferences = preferences_form.save(commit=False)

                # Keep the legacy business name in sync with the outlet name.
                preferences.business_name = updated_outlet.name
                preferences.save()

            messages.success(
                request,
                "Outlet settings updated successfully."
            )

            return redirect("main:store-settings")

        messages.error(
            request,
            "Please correct the highlighted fields and try again."
        )

    else:
        profile_form = OutletProfileForm(instance=outlet)
        preferences_form = OutletPreferencesForm(instance=settings)

    context = {
        "organisation": organisation,
        "membership": membership,
        "outlet": outlet,
        "outlets": request.workspace_outlets,
        "profile_form": profile_form,
        "preferences_form": preferences_form,
        "add_form": add_form,
        "is_owner": role_code == "owner",
        "is_outlet_manager": role_code in ("owner", "admin", "manager"),
    }

    return render(
        request,
        "main/outlet-settings.html",
        context,
    )


def delete_outlet(request, outlet):
    membership = request.workspace_membership
    organisation = request.workspace_organisation

    # Only Owner can delete an outlet.
    if membership.role.code != "owner":
        return HttpResponseForbidden(
            "Only the organisation owner can delete outlets."
        )

    # Verify that the outlet belongs to this organisation.
    if outlet.organisation_id != organisation.id:
        return HttpResponseForbidden("Invalid outlet.")

    with transaction.atomic():
        # Serialize deactivation requests for this organisation.
        OrganisationMaster.objects.select_for_update().get(pk=organisation.pk)
        active_outlets = OutletMaster.objects.select_for_update().filter(
            organisation=organisation, is_active=True,
        )
        current_outlet = active_outlets.filter(pk=outlet.pk).first()
        if current_outlet is None:
            return redirect("main:store-settings")
        if not active_outlets.exclude(pk=current_outlet.pk).exists():
            messages.error(request, "You cannot delete the last active outlet.")
            return redirect("main:store-settings")

        # Remove only assignments to this outlet.
        UserOutletAssignmentMaster.objects.filter(
            outlet=current_outlet
        ).delete()

        # Soft delete: preserve the outlet and its historical records.
        current_outlet.is_active = False
        current_outlet.save(update_fields=["is_active"])

    # Clear the selected outlet from the current session.
    if str(request.session.get("active_outlet_id")) == str(outlet.id):
        request.session.pop("active_outlet_id", None)

    messages.success(
        request,
        f'"{outlet.name}" has been deactivated successfully.'
    )

    return redirect("main:store-settings")
