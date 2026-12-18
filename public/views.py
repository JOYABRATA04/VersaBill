import logging
import uuid
from time import perf_counter

from django.conf import settings
from django.core.signing import BadSignature
from django.db import IntegrityError
from django.db.models import Case, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from redis.exceptions import RedisError

from main.models import HotLeadMaster, PlatformSettingMaster

from .contact_limits import contact_rate_limited
from .forms import ContactEnquiryForm
from .marketing import protect_public_html
from .seo import indexable_pages, page_metadata, public_origin


logger = logging.getLogger(__name__)
CONTACT_RECEIPT = "minty_contact_received"
CONTACT_RECEIPT_AGE = 60
CONTACT_SUCCESS = "Thank you. The Minty team has received your enquiry."


def save_contact_enquiry(submission_id, details):
    # Read the current switch within the INSERT so there is no extra database
    # round trip or stale cache after a Superadmin edit.
    configured = PlatformSettingMaster.objects.filter(pk=1).values("hot_lead_confirmation_enabled")
    enabled = Coalesce(Subquery(configured[:1]), Value(True))
    status = HotLeadMaster.ConfirmationStatus
    try:
        HotLeadMaster.objects.create(
            submission_id=submission_id,
            confirmation_status=Case(
                When(enabled, then=Value(status.PENDING)),
                default=Value(status.DISABLED),
            ),
            **details,
        )
    except IntegrityError:
        if not HotLeadMaster.objects.filter(submission_id=submission_id).exists():
            raise
        return False
    return True


def contact_form_error(request, form, wants_json, status, message=None):
    if message:
        form.add_error(None, message)
    if wants_json:
        return JsonResponse({
            "errors": {
                name: ["Reload this page and try again."] if name == "submission_id" else list(errors)
                for name, errors in form.errors.items()
            },
        }, status=status)
    return render(request, "public/contact.html", {
        "form": form, "seo": contact_metadata(request),
    }, status=status)


def contact_metadata(request):
    return page_metadata("contact", public_origin(request), "contact" in indexable_pages())


@protect_public_html
@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def contact(request):
    path = reverse("contact")
    if request.method != "POST":
        try:
            received = request.get_signed_cookie(CONTACT_RECEIPT, max_age=CONTACT_RECEIPT_AGE) == "1"
        except (KeyError, BadSignature):
            received = False
        subject = request.GET.get("subject")
        initial = {"subject": subject} if subject in HotLeadMaster.EnquiryType.values else {}
        response = render(request, "public/contact.html", {
            "form": ContactEnquiryForm(initial=initial),
            "seo": contact_metadata(request),
            "enquiry_received": received,
        })
        if request.method == "GET" and CONTACT_RECEIPT in request.COOKIES:
            response.delete_cookie(CONTACT_RECEIPT, path=path, samesite="Lax")
        return response

    wants_json = request.headers.get("Accept") == "application/json"
    form = ContactEnquiryForm(request.POST)
    if not form.is_valid():
        return contact_form_error(request, form, wants_json, 400)

    details = form.cleaned_data.copy()
    submission_id = details.pop("submission_id")
    rate_started = perf_counter()
    try:
        limited = contact_rate_limited(request, details["email"])
    except RedisError as exc:
        logger.warning("Contact rate limiter unavailable (%s)", type(exc).__name__)
        return contact_form_error(
            request, form, wants_json, 503,
            "We cannot receive your enquiry right now. Please try again shortly.",
        )
    finally:
        request.contact_rate_limit_ms = (perf_counter() - rate_started) * 1000
    if limited:
        return contact_form_error(
            request, form, wants_json, 429,
            "You have sent several enquiries recently. Please try again later.",
        )

    save_started = perf_counter()
    try:
        created = save_contact_enquiry(submission_id, details)
    finally:
        request.contact_persist_ms = (perf_counter() - save_started) * 1000
    if wants_json:
        return JsonResponse({
            "message": CONTACT_SUCCESS,
            "submission_id": str(uuid.uuid4()),
        }, status=201 if created else 200)

    response = HttpResponseRedirect(path + "#contact-form", status=303)
    response.set_signed_cookie(
        CONTACT_RECEIPT, "1", max_age=CONTACT_RECEIPT_AGE,
        path=path, httponly=True, secure=settings.CSRF_COOKIE_SECURE, samesite="Lax",
    )
    return response
