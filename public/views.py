from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from main.models import HotLeadMaster, PlatformSettingMaster
from main.request_limits import client_ip, hash_key, rate_limit

from .forms import ContactEnquiryForm

# Create your views here.

def index(request):
    return render(request, 'public/index.html')

def about(request):
    return render(request, 'public/about.html')

def pricing(request):
    return render(request, 'public/pricing.html')

@require_http_methods(["GET", "HEAD", "POST"])
def contact(request):
    if request.method != "POST":
        return render(request, "public/contact.html", {
            "form": ContactEnquiryForm(),
            "enquiry_received": request.session.pop("minty_contact_received", False),
        })

    form = ContactEnquiryForm(request.POST)
    if not form.is_valid():
        return render(request, "public/contact.html", {"form": form}, status=400)

    details = form.cleaned_data.copy()
    submission_id = details.pop("submission_id")
    address_key = hash_key(details["email"].casefold())
    ip_key = hash_key(client_ip(request))
    if rate_limit(f"minty:contact:ip:{ip_key}", 12, 15 * 60) or rate_limit(
        f"minty:contact:email:{address_key}", 3, 60 * 60,
    ):
        form.add_error(None, "You have sent several enquiries recently. Please try again later.")
        return render(request, "public/contact.html", {"form": form}, status=429)

    confirmation_enabled = PlatformSettingMaster.get_settings().hot_lead_confirmation_enabled
    status = HotLeadMaster.ConfirmationStatus
    HotLeadMaster.objects.get_or_create(
        submission_id=submission_id,
        defaults={**details, "confirmation_status": status.PENDING if confirmation_enabled else status.DISABLED},
    )
    request.session["minty_contact_received"] = True
    return redirect(reverse("contact") + "#contact-form")

def privacy_policy(request):
    return render(request, 'public/privacy-policy.html')

def terms_of_service(request):
    return render(request, 'public/terms.html')
