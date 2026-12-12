import hashlib
import logging
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlencode
from django.utils.html import strip_tags
from html import unescape
import requests

from django.contrib import messages
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from .access_control import has_permission, workspace_required
from .models import (
    HsnSacMaster,
    HsnSacTaxRateMaster,
    MenuCategoryMaster,
    MenuItemHsnSacVerificationMaster,
    MenuItemMaster,
    OrganisationGSTSettingsMaster,
)


OPENVERSE_SEARCH_URL = "https://api.openverse.org/v1/images/"
SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"

ITEMS_PER_PAGE = 24
MAX_AMOUNT = Decimal("99999999.99")
TWO_PLACES = Decimal("0.01")
IMAGE_SESSION_KEY = "item_image_candidates"
IMAGE_SESSION_LIMIT = 60
IMAGE_CACHE_SECONDS = 60 * 60

logger = logging.getLogger(__name__)


# =========================================================
# Small helpers
# =========================================================


def _safe_error(exc):
    """
    Describe a requests exception WITHOUT its message, because the message
    contains the full URL (and therefore the SerpApi key).
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return type(exc).__name__ + (f" (HTTP {status})" if status else "")


def _is_ajax(request):
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _is_https_url(value, max_length=1000):
    return (
        isinstance(value, str)
        and value.startswith("https://")
        and len(value) <= max_length
    )


def _rate_limited(request, scope, limit=30, window=60):
    """Very small per-user fixed-window rate limiter backed by the cache."""
    identity = (
        request.user.pk
        if request.user.is_authenticated
        else request.META.get("REMOTE_ADDR", "anonymous")
    )
    key = f"ratelimit:{scope}:{identity}"

    cache.add(key, 0, window)

    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, window)
        count = 1

    return count > limit


def _money(value):
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _parse_amount(value, label):
    """Parse a non-negative money amount with at most 2 decimals."""
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError(f"Please enter a valid {label}.")

    if not amount.is_finite() or amount < 0:
        raise ValidationError(f"Please enter a valid {label}.")

    if amount > MAX_AMOUNT:
        raise ValidationError(f"The {label} is too large.")

    if amount != amount.quantize(TWO_PLACES):
        raise ValidationError(f"The {label} can have at most 2 decimal places.")

    return amount.quantize(TWO_PLACES)


def _form_error(request, message, status=400):
    if _is_ajax(request):
        return JsonResponse({"success": False, "message": message}, status=status)

    messages.error(request, message)
    return redirect("main:items")


def _form_success(request, message):
    messages.success(request, message)

    if _is_ajax(request):
        return JsonResponse({
            "success": True,
            "message": message,
            "redirect": reverse("main:items"),
        })

    return redirect("main:items")


# =========================================================
# Image search
# =========================================================


def _image_search_tokens(value):
    """Return useful lowercase search tokens, preserving model numbers."""
    value = re.sub(r"[^a-zA-Z0-9]+", " ", value.lower())
    ignored = {"the", "and", "for", "with", "from", "photo", "image", "picture", "product"}
    return [token for token in value.split() if token not in ignored and len(token) > 1]


def _image_relevance_score(item_name, title, source=""):
    """Simple title relevance score to keep unrelated results out."""
    wanted = set(_image_search_tokens(item_name))
    if not wanted:
        return 0.0
    found = set(_image_search_tokens(f"{title} {source}"))
    return len(wanted & found) / len(wanted)


# Curated synonyms disambiguate common Indian food names; not tax rules.
FOOD_ALIASES = {
    "egg roll": ("kolkata egg roll", "indian egg roll", "egg kati roll", "egg kathi roll", "egg wrap"),
    "chicken roll": ("chicken kati roll", "chicken kathi roll", "indian chicken wrap"),
    "momo": ("momo dumplings", "steamed momo"),
    "momos": ("momo dumplings", "steamed momo"),
    "chowmein": ("chow mein noodles",),
    "maggi": ("maggi noodles",),
}


def _image_queries(item_name):
    name = " ".join(item_name.lower().split())
    return list(dict.fromkeys([*FOOD_ALIASES.get(name, ()), item_name]))[:4]


def _matches_item_image(item_name, title, tags=""):
    name = " ".join(item_name.lower().split())
    text = f"{title} {tags}".lower()
    words = set(_image_search_tokens(text))
    if name in FOOD_ALIASES:
        if words & {"easter", "president", "whitehouse", "festival", "event", "parade", "politician"} or "white house" in text or "egg roll man" in text:
            return False
        food = {"food", "dish", "recipe", "cuisine", "indian", "kolkata", "kati", "kathi", "wrap", "dumplings", "dumpling", "noodles", "fried", "steamed", "restaurant", "cooking"}
        return bool(words & food) and any(set(_image_search_tokens(alias)) <= words for alias in (name, *FOOD_ALIASES[name]))
    wanted = set(_image_search_tokens(name))
    return bool(wanted) and wanted <= words


def _search_commons_images(item_name):
    images = []
    for query in _image_queries(item_name):
        response = requests.get("https://commons.wikimedia.org/w/api.php", params={
            "action": "query", "generator": "search", "gsrsearch": f'{query} filetype:bitmap',
            "gsrnamespace": 6, "gsrlimit": 15, "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": 600, "format": "json", "formatversion": 2,
        }, headers={"User-Agent": "VersaBill/1.0 (https://codefy.in/)"}, timeout=(3, 6))
        response.raise_for_status()
        for page in response.json().get("query", {}).get("pages", []):
            info = (page.get("imageinfo") or [{}])[0]
            meta = info.get("extmetadata", {})
            def value(key):
                return unescape(strip_tags(str(meta.get(key, {}).get("value", "")))).strip()
            title = page.get("title", "").removeprefix("File:")
            description = value("ImageDescription") + " " + value("Categories")
            if not _matches_item_image(item_name, title, description):
                continue
            license_name = value("LicenseShortName")
            license_url = value("LicenseUrl")
            if not re.fullmatch(r"CC BY(?:-SA)? [1-4]\.[0-9]|CC0(?: 1\.0)?|Public domain", license_name, re.I):
                continue
            if not license_url and license_name.lower() == "public domain":
                license_url = "https://commons.wikimedia.org/wiki/Help:Public_domain"
            if not _is_https_url(license_url):
                continue
            urls = [info.get("url"), info.get("thumburl") or info.get("url"), info.get("descriptionurl")]
            if not all(_is_https_url(url) for url in urls) or min(info.get("width", 0), info.get("height", 0)) < 300:
                continue
            if info.get("mime") not in ("image/jpeg", "image/png", "image/webp"):
                continue
            images.append(dict(image_url=urls[0], thumbnail_url=urls[1], source_url=urls[2],
                creator=value("Artist")[:255] or "See source", creator_url="", license=license_name,
                license_url=license_url, title=title, provider="Wikimedia Commons", rights_verified=True))
        if images:
            break
    return images[:8]


def _search_serpapi_images(item_name):
    """Return general web image results when an optional SerpApi key is set.

    Google Images results are NOT guaranteed to be commercially licensed.
    We label their rights as unverified and preserve the source page for review.
    """
    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return []

    response = requests.get(
        SERPAPI_SEARCH_URL,
        params={
            "engine": "google_images",
            "q": _image_queries(item_name)[0],
            "api_key": api_key,
            "gl": "in",
            "hl": "en",
            "safe": "active",
            "ijn": 0,
        },
        headers={"Accept": "application/json", "User-Agent": "VersaBill/1.0"},
        timeout=(5, 20),
    )
    response.raise_for_status()
    payload = response.json()

    images = []
    for result in payload.get("images_results", [])[:12]:
        if not _matches_item_image(item_name, result.get("title") or ""):
            continue
        image_url = (result.get("original") or "").strip()
        thumbnail_url = (result.get("thumbnail") or "").strip()
        source_url = (result.get("link") or "").strip()
        if not all(_is_https_url(url) for url in (image_url, thumbnail_url, source_url)):
            continue

        width = result.get("original_width")
        height = result.get("original_height")
        if isinstance(width, int) and isinstance(height, int) and min(width, height) < 300:
            continue

        images.append({
            "image_url": image_url,
            "thumbnail_url": thumbnail_url,
            "source_url": source_url,
            "creator": (result.get("source") or "Source website")[:255],
            "creator_url": source_url,
            "license": "Unverified — check source usage rights",
            "license_url": (
                result.get("license_details_url")
                if _is_https_url(result.get("license_details_url"))
                else source_url
            ),
            "title": result.get("title") or item_name,
            "width": width,
            "height": height,
            "provider": "Google Images",
            "rights_verified": False,
            "is_product": bool(result.get("is_product")),
        })

    # Prefer results whose titles actually contain the entered brand/model words.
    images.sort(
        key=lambda image: (
            _image_relevance_score(item_name, image.get("title", ""), image.get("creator", "")),
            image.get("is_product", False),
        ),
        reverse=True,
    )
    return images[:8]


class OpenverseUnavailable(Exception):
    pass


def _openverse_get(**options):
    cooldown_key = "openverse:search-unavailable"
    if cache.get(cooldown_key):
        raise OpenverseUnavailable

    for attempt in range(2):
        try:
            response = requests.get(OPENVERSE_SEARCH_URL, **options)
        except requests.exceptions.Timeout:
            reason = "request timed out"
        except requests.exceptions.RequestException as exc:
            reason = _safe_error(exc)
            break
        else:
            status = response.status_code
            if 200 <= status < 300 or status == 401 and "Authorization" in options["headers"]:
                return response
            reason = f"HTTP {status}"
            if status not in (502, 503, 504):
                break

    if cache.add(cooldown_key, True, timeout=60):
        logger.warning("Openverse search unavailable (%s). Pausing requests for 60 seconds.", reason)
    raise OpenverseUnavailable


def _search_openverse_images(item_name):
    """Search Openverse for commercially usable photographs only."""
    queries = _image_queries(item_name)

    headers = {
        "User-Agent": "VersaBill/1.0 (https://codefy.in/)",
        "Accept": "application/json",
    }

    # Optional: registered Openverse credentials raise the rate limit.
    token = os.environ.get("OPENVERSE_API_TOKEN", "").strip()
    rejected_token_key = None
    if token:
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        rejected_token_key = f"openverse:rejected-token:{fingerprint}"
    if rejected_token_key and not cache.get(rejected_token_key):
        headers["Authorization"] = f"Bearer {token}"

    collected = {}
    for query in queries:
        params = {
            "q": query,
            "page": 1,
            "page_size": 30 if "Authorization" in headers else 10,
            "license_type": "commercial",
            "category": "photograph",
            "mature": "false",
        }
        # An explicit no-op auth handler stops Requests from applying ~/.netrc
        # credentials to searches meant to be anonymous.
        request_options = {
            "params": params,
            "timeout": (3, 4),
            "auth": lambda prepared_request: prepared_request,
            "allow_redirects": False,
        }
        response = _openverse_get(headers=headers, **request_options)
        if response.status_code == 401 and "Authorization" in headers:
            cache.set(rejected_token_key, True, timeout=600)
            logger.warning("Openverse rejected the configured token. Retrying without authentication.")
            headers = {key: value for key, value in headers.items() if key != "Authorization"}
            request_options["params"] = {**params, "page_size": 10}
            response = _openverse_get(headers=headers, **request_options)
        response.raise_for_status()
        data = response.json()

        for result in data.get("results", []):
            image_url = (result.get("url") or "").strip()
            thumbnail_url = (result.get("thumbnail") or image_url).strip()
            source_url = (result.get("foreign_landing_url") or result.get("detail_url") or "").strip()
            if not all(_is_https_url(url) for url in (image_url, thumbnail_url, source_url)):
                continue

            license_code = (result.get("license") or "").lower()
            if license_code not in {"by", "by-sa", "cc0", "pdm"}:
                continue

            width, height = result.get("width"), result.get("height")
            if isinstance(width, int) and isinstance(height, int) and min(width, height) < 300:
                continue
            title = result.get("title") or ""
            tags = " ".join(tag.get("name", "") for tag in result.get("tags") or [] if isinstance(tag, dict))
            if not _matches_item_image(item_name, title, tags):
                continue
            title = title or item_name
            creator = (result.get("creator") or "Unknown creator")[:255]
            score = _image_relevance_score(item_name, title, creator)

            key = result.get("id") or image_url
            collected[key] = {
                "image_url": image_url,
                "thumbnail_url": thumbnail_url,
                "source_url": source_url,
                "creator": creator,
                "creator_url": (
                    result.get("creator_url")
                    if _is_https_url(result.get("creator_url"))
                    else ""
                ),
                "license": (
                    (result.get("license") or "").upper()
                    + (" " + str(result.get("license_version")) if result.get("license_version") else "")
                ).strip()[:80],
                "license_url": (
                    result.get("license_url")
                    if _is_https_url(result.get("license_url"))
                    else source_url
                ),
                "title": title,
                "width": result.get("width"),
                "height": result.get("height"),
                "provider": "Openverse",
                "rights_verified": True,
                "relevance": score,
            }

        if collected:
            break

    results = list(collected.values())
    results.sort(key=lambda image: image.get("relevance", 0), reverse=True)
    return results[:8]


def _remember_image_candidates(request, images):
    """
    Remember the attribution data of images we showed this user.

    When an item is saved we take the licence/source details from here,
    NOT from the browser, so they cannot be forged.
    """
    stored = request.session.get(IMAGE_SESSION_KEY, {})

    for image in images:
        stored[image["image_url"]] = {
            "thumbnail_url": image.get("thumbnail_url", ""),
            "source_url": image.get("source_url", ""),
            "creator": image.get("creator", ""),
            "creator_url": image.get("creator_url", ""),
            "license": image.get("license", ""),
            "license_url": image.get("license_url", ""),
        }

    while len(stored) > IMAGE_SESSION_LIMIT:
        stored.pop(next(iter(stored)))

    request.session[IMAGE_SESSION_KEY] = stored
    request.session.modified = True


@require_GET
@workspace_required(permission="products.manage", require_outlet=False)
def search_item_images(request):
    """Search product-oriented web images and commercially licensed photos.

    Optional product/web image provider:
        SERPAPI_API_KEY environment variable.

    SerpApi/Google Images results are previews only; their licences are not
    verified by the API. Openverse results are filtered to commercial-use
    licences. The user must review the source before saving.
    """
    item_name = request.GET.get("q", "").strip()

    if len(item_name) < 2:
        return JsonResponse(
            {"success": False, "message": "Enter at least 2 characters.", "images": []},
            status=400,
        )
    if len(item_name) > 180:
        return JsonResponse(
            {"success": False, "message": "Item name cannot exceed 180 characters.", "images": []},
            status=400,
        )

    if _rate_limited(request, "item-image-search", limit=30, window=60):
        return JsonResponse(
            {"success": False, "message": "Too many searches. Please wait a moment.", "images": []},
            status=429,
        )

    has_serpapi = bool(os.environ.get("SERPAPI_API_KEY", "").strip())
    cache_key = "itemimg:v3:" + hashlib.sha1(
        f"{has_serpapi}:{item_name.lower()}".encode("utf-8")
    ).hexdigest()

    images = cache.get(cache_key)
    provider_errors = []

    if images is None:
        images = []

        # Product/web results first: useful for exact brand and model searches.
        if has_serpapi:
            try:
                images.extend(_search_serpapi_images(item_name))
            except requests.exceptions.RequestException as exc:
                logger.warning("SerpApi image search failed: %s", _safe_error(exc))
                provider_errors.append("Product image search is temporarily unavailable.")
            except (ValueError, TypeError, KeyError) as exc:
                logger.warning("Invalid SerpApi image response: %s", type(exc).__name__)
                provider_errors.append("Product image search returned an invalid response.")

        # Add commercially licensed photographs from Openverse.
        try:
            openverse_images = _search_openverse_images(item_name)
            existing_urls = {image["image_url"] for image in images}
            images.extend(
                image for image in openverse_images
                if image["image_url"] not in existing_urls
            )
        except (OpenverseUnavailable, requests.RequestException):
            provider_errors.append("Image suggestions are temporarily unavailable. Try again shortly, or save the item without an image.")
        except (ValueError, TypeError, KeyError) as exc:
            logger.warning("Invalid Openverse response: %s", type(exc).__name__)
            provider_errors.append("Openverse returned an invalid response.")

        if len(images) < 4:
            try:
                images.extend(_search_commons_images(item_name))
            except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
                logger.warning("Commons search failed: %s", _safe_error(exc))
                provider_errors.append("Wikimedia Commons temporarily unavailable.")
        # Licensed candidates first, deduplicate by original URL.
        images.sort(key=lambda image: not image.get("rights_verified", False))
        images = list({image["image_url"]: image for image in reversed(images)}.values())[::-1][:8]

        # Briefly cache successful empty searches as well.
        if images:
            cache.set(cache_key, images, IMAGE_CACHE_SECONDS)
        elif not provider_errors:
            cache.set(cache_key, [], 120)

    if images:
        _remember_image_candidates(request, images)

    if images:
        message = "Images found. Check each source and usage rights before using it."
    elif provider_errors:
        message = " ".join(dict.fromkeys(provider_errors))
    else:
        message = "No relevant images found. Try the brand and model name, or a shorter item name."

    return JsonResponse({
        "success": bool(images) or not provider_errors,
        "images": images,
        "message": message,
        "providers": (["Google Images"] if has_serpapi else []) + ["Openverse", "Wikimedia Commons"],
        "serpapi_enabled": has_serpapi,
    })


# =========================================================
# HSN / SAC
# =========================================================


def get_available_hsn_sac_rates():
    """
    Return centrally maintained HSN/SAC rates that are effective today.
    """

    today = timezone.localdate()

    return (
        HsnSacTaxRateMaster.objects
        .filter(
            is_active=True,
            hsn_sac__is_active=True,
            effective_from__lte=today,
        )
        .filter(
            Q(effective_until__isnull=True)
            | Q(effective_until__gte=today)
        )
        .select_related("hsn_sac")
        .order_by(
            "hsn_sac__code",
            "-effective_from",
        )
    )


@require_GET
@workspace_required(permission="products.manage", require_outlet=False)
def search_hsn_sac(request):
    """
    Search the central HSN/SAC catalogue using item name and description.

    Returns at most five classifications with a currently effective tax rate.
    Suggestions are never selected automatically.
    """

    query = request.GET.get("q", "").strip()

    if len(query) < 2:
        return JsonResponse({
            "success": True,
            "results": [],
            "low_confidence": True,
            "message": "Enter at least two characters.",
        })

    if len(query) > 500:
        return JsonResponse({
            "success": False,
            "results": [],
            "message": "Search text is too long.",
        }, status=400)

    if _rate_limited(request, "hsn-search", limit=60, window=60):
        return JsonResponse({
            "success": False,
            "results": [],
            "message": "Too many searches. Please wait a moment.",
        }, status=429)

    stop_words = {
        "and", "or", "the", "a", "an", "with", "for",
        "of", "in", "on", "to", "item", "product",
    }

    def tokens(value):
        return {
            word for word in re.findall(r"[a-z0-9]+", (value or "").lower())
            if len(word) > 1 and word not in stop_words
        }

    name = request.GET.get("name", "").strip()[:180].lower()
    name_tokens = tokens(name)
    query_tokens = tokens(query)
    query_lower = query.lower()

    if not query_tokens:
        return JsonResponse({
            "success": True,
            "results": [],
            "low_confidence": True,
            "message": "Enter a more descriptive search.",
        })

    restaurant_food = bool(query_tokens & {"roll", "momo", "momos", "maggi", "noodles", "chowmein", "pizza", "biryani", "sandwich", "burger", "thali"}) and bool(re.search(r"restaurant|café|cafe|food", request.workspace_organisation.business_category, re.I))
    # This is a candidate for restaurant service, not an automatic tax decision.
    service_code = "996331" if restaurant_food else ""
    from .classification_lookup import online_candidates

    def no_rate_response(message):
        candidates, warning = online_candidates(query, service_code=service_code)
        return JsonResponse({"success": True, "results": [], "low_confidence": True,
            "message": message, "unverified_results": candidates, "lookup_warning": warning})

    if not HsnSacMaster.objects.filter(is_active=True).exists():
        return no_rate_response("The local HSN/SAC catalogue is empty. Online codes below are references only; ask the platform administrator to import verified rates.")
    if not get_available_hsn_sac_rates().exists():
        return no_rate_response("No currently effective tax rates are configured. Online codes below are references only.")

    # Narrow the catalogue in the database instead of loading every row.
    candidate_filter = Q(code__icontains=query_lower)
    if service_code:
        candidate_filter |= Q(code=service_code)

    lookup_tokens = sorted(name_tokens, key=lambda word: (-len(word), word))
    lookup_tokens += sorted(query_tokens - name_tokens, key=lambda word: (-len(word), word))
    for token in lookup_tokens[:8]:
        candidate_filter |= (
            Q(description__icontains=token)
            | Q(code__icontains=token)
            | Q(search_keywords__icontains=token)
        )

    catalogue = list(
        HsnSacMaster.objects
        .filter(is_active=True)
        .filter(candidate_filter)
        .only(
            "id",
            "code",
            "classification_type",
            "description",
            "search_keywords",
        )[:400]
    )

    # Keep only the latest effective rate for each candidate classification.
    rate_map = {}

    for rate in (
        get_available_hsn_sac_rates()
        .filter(hsn_sac_id__in=[c.pk for c in catalogue])
        .order_by("hsn_sac_id", "-effective_from", "-pk")
    ):
        rate_map.setdefault(rate.hsn_sac_id, rate)

    ranked = []

    for classification in catalogue:
        rate = rate_map.get(classification.pk)

        # Do not suggest a classification without a current tax treatment.
        if not rate:
            continue

        description = classification.description or ""
        keywords = classification.search_keywords or []
        if isinstance(keywords, str):
            keywords = [keywords]

        keyword_text = " ".join(
            str(keyword) for keyword in keywords
            if isinstance(keyword, str)
        )

        searchable_tokens = tokens(f"{description} {keyword_text}")
        code_lower = classification.code.lower()

        score = 35 if service_code and classification.code == service_code else 0

        if query_lower in description.lower():
            score += 10

        if query_lower in keyword_text.lower():
            score += 12

        if query_lower == code_lower:
            score += 30
        elif query_lower in code_lower:
            score += 15

        overlap = query_tokens.intersection(searchable_tokens)
        # A raw ingredient match must not masquerade as a prepared dish.
        if not (service_code and classification.code == service_code) and not query_lower.isdigit():
            if name_tokens and not name_tokens.issubset(searchable_tokens):
                continue
            if not name_tokens and not query_tokens.issubset(searchable_tokens):
                continue
        score += len(overlap) * 4
        score += 6 * len(name_tokens.intersection(searchable_tokens))
        if name and (name in description.lower() or name in keyword_text.lower()):
            score += 14

        # Reward a strong proportion of matching search terms.
        score += int(10 * len(overlap) / len(query_tokens))

        if score <= 0:
            continue

        ranked.append({
            "id": rate.pk,
            "code": classification.code,
            "description": description,
            "classification_type": classification.classification_type,
            "tax_treatment": rate.tax_treatment,
            "tax_treatment_label": rate.get_tax_treatment_display(),
            "gst_rate": str(rate.gst_rate),
            "cess_rate": str(rate.cess_rate),
            "effective_from": rate.effective_from.isoformat(),
            "effective_until": (
                rate.effective_until.isoformat()
                if rate.effective_until else None
            ),
            "score": min(score, 100),
            "service_context": bool(service_code and classification.code == service_code),
        })

    ranked.sort(key=lambda result: (-result["score"], result["code"]))

    results = ranked[:5]
    low_confidence = not results or results[0]["score"] < 30
    if not results or low_confidence:
        return no_rate_response("No strong match with an effective verified rate. Check the online code references or search by exact code.")

    return JsonResponse({
        "success": True,
        "results": results,
        "low_confidence": low_confidence,
        "message": (
            "Review the classifications before confirming."
            if results and not low_confidence
            else ("Matching classifications exist but have no currently effective tax rate." if catalogue and not rate_map else "No strong match found in the local catalogue. Search by verified HSN/SAC code or ask the administrator to add relevant keywords.")
        ),
    })


# =========================================================
# Pricing
# =========================================================


def get_item_price_breakdown(item, selling_price=None, price_mode=None, *, gst_enabled=None):
    """
    Calculate item price, GST, cess and packaging charge.

    price_mode:
        exclusive = GST is added to the entered price.
        inclusive = GST is already included in the entered price.

    Pass price_mode when calling this in a loop to avoid one query per item.
    Packaging is shown separately in this calculation.
    """

    ZERO = Decimal("0.00")
    ONE_HUNDRED = Decimal("100")

    price = _money(
        selling_price if selling_price is not None
        else item.selling_price
    )

    if price_mode is None or gst_enabled is None:
        settings_row = (
            OrganisationGSTSettingsMaster.objects
            .filter(organisation_id=item.organisation_id)
            .only("price_mode", "enable_gst_billing")
            .first()
        )
        if price_mode is None:
            price_mode = (
                settings_row.price_mode if settings_row
                else OrganisationGSTSettingsMaster.PRICE_EXCLUSIVE
            )
        if gst_enabled is None:
            gst_enabled = bool(settings_row and settings_row.enable_gst_billing)

    gst_rate = ZERO
    cess_rate = ZERO
    gst_amount = ZERO
    cess_amount = ZERO
    taxable_value = price
    final_price = price

    applies_gst = bool(gst_enabled and item.apply_gst and item.hsn_sac_tax_rate_id)
    if applies_gst:
        tax_rate = item.hsn_sac_tax_rate

        gst_rate = Decimal(tax_rate.gst_rate or ZERO)
        cess_rate = Decimal(tax_rate.cess_rate or ZERO)
        total_rate = gst_rate + cess_rate

        if price_mode == OrganisationGSTSettingsMaster.PRICE_INCLUSIVE:
            # Extract GST and cess from the entered price. The taxable value
            # is rounded first and the tax is what remains, so
            # taxable + GST + cess always equals the entered price exactly.
            if total_rate:
                taxable_value = _money(price * ONE_HUNDRED / (ONE_HUNDRED + total_rate))
                total_tax = price - taxable_value

                gst_amount = _money(total_tax * gst_rate / total_rate)
                cess_amount = total_tax - gst_amount

            final_price = price

        else:
            taxable_value = price
            gst_amount = _money(taxable_value * gst_rate / ONE_HUNDRED)
            cess_amount = _money(taxable_value * cess_rate / ONE_HUNDRED)
            final_price = _money(taxable_value + gst_amount + cess_amount)

    # Packaging is configured exclusively at item level.
    packaging_charge = _money(
        item.packaging_charge or ZERO
    )

    return {
        "base_price": price,
        "taxable_value": _money(taxable_value),
        "gst_rate": gst_rate,
        "gst_amount": gst_amount,
        "cess_rate": cess_rate,
        "cess_amount": cess_amount,
        "final_price": _money(final_price),
        "packaging_charge": packaging_charge,
        "total_with_packaging": _money(final_price + packaging_charge),
        "price_mode": price_mode,
        "applies_gst": applies_gst,
    }


# =========================================================
# Pages and actions
# =========================================================


@workspace_required(permission="products.view", require_outlet=False)
def items_page(request):
    organisation = request.workspace_organisation

    base_queryset = MenuItemMaster.objects.filter(organisation=organisation)

    # Summary numbers are computed on the server for the whole catalogue.
    stats = base_queryset.aggregate(
        total=Count("pk"),
        active=Count("pk", filter=Q(is_active=True)),
        gst=Count("pk", filter=Q(apply_gst=True)),
    )
    stats["inactive"] = stats["total"] - stats["active"]

    # Filters
    query = request.GET.get("q", "").strip()[:100]
    category_id = request.GET.get("category", "").strip()
    status = request.GET.get("status", "all").strip()

    if status not in ("all", "active", "inactive"):
        status = "all"

    if not category_id.isdecimal():
        category_id = ""

    queryset = base_queryset.select_related(
        "category",
        "hsn_sac_tax_rate",
        "hsn_sac_tax_rate__hsn_sac",
    )

    if query:
        queryset = queryset.filter(
            Q(name__icontains=query) | Q(category__name__icontains=query)
        )

    if category_id:
        queryset = queryset.filter(category_id=int(category_id))

    if status == "active":
        queryset = queryset.filter(is_active=True)
    elif status == "inactive":
        queryset = queryset.filter(is_active=False)

    queryset = queryset.order_by("display_order", "name", "pk")

    page_obj = Paginator(queryset, ITEMS_PER_PAGE).get_page(request.GET.get("page"))

    categories = (
        MenuCategoryMaster.objects
        .filter(organisation=organisation, is_active=True)
        .order_by("display_order", "name")
    )

    gst_settings = OrganisationGSTSettingsMaster.objects.filter(
        organisation=organisation,
    ).first()

    gst_enabled = bool(gst_settings and gst_settings.enable_gst_billing)

    price_mode = (
        gst_settings.price_mode
        if gst_settings
        else OrganisationGSTSettingsMaster.PRICE_EXCLUSIVE
    )

    item_list = list(page_obj.object_list)

    for item in item_list:
        item.price_details = get_item_price_breakdown(
            item, price_mode=price_mode, gst_enabled=gst_enabled,
        )

    # Pagination links keep the active filters.
    params = {}
    if query:
        params["q"] = query
    if category_id:
        params["category"] = category_id
    if status != "all":
        params["status"] = status

    def page_url(number):
        return "?" + urlencode({**params, "page": number})

    return render(
        request,
        "main/items.html",
        {
            "items": item_list,
            "page_obj": page_obj,
            "prev_url": page_url(page_obj.previous_page_number()) if page_obj.has_previous() else "",
            "next_url": page_url(page_obj.next_page_number()) if page_obj.has_next() else "",
            "categories": categories,
            "gst_enabled": gst_enabled,
            "gst_settings": gst_settings,
            "price_mode": price_mode,
            "can_manage_items": has_permission(request.workspace_membership, "products.manage"),
            "can_manage_tax": has_permission(request.workspace_membership, "settings.manage"),
            "stats": stats,
            "filter_query": query,
            "filter_category": category_id,
            "filter_status": status,
            "has_filters": bool(query or category_id or status != "all"),
            "current_url": request.get_full_path(),
        },
    )


@require_POST
@workspace_required(permission="products.manage", require_outlet=False)
def create_item(request):
    return _save_item(request)


@workspace_required(permission="products.manage", require_outlet=False)
def edit_item(request, item_id):
    item = MenuItemMaster.objects.filter(pk=item_id, organisation=request.workspace_organisation).select_related("category", "hsn_sac_tax_rate__hsn_sac").first()
    if item is None:
        return JsonResponse({"success": False, "message": "Item not found."}, status=404)
    if request.method == "POST":
        return _save_item(request, item)
    if request.method != "GET":
        return JsonResponse({"success": False, "message": "Method not allowed."}, status=405)
    rate = item.hsn_sac_tax_rate
    return JsonResponse({"success": True, "item": {
        "name": item.name, "description": item.description, "category": item.category_id,
        "category_name": item.category.name,
        "selling_price": str(item.selling_price), "apply_gst": item.apply_gst,
        "hsn_sac_tax_rate": rate.pk if rate else None,
        "hsn_label": f"{rate.hsn_sac.code} — {rate.hsn_sac.description} | GST {rate.gst_rate}%" if rate else "",
        "packaging_charge": str(item.packaging_charge or Decimal("0.00")),
        "track_inventory": item.track_inventory, "stock_unit": item.stock_unit, "sku":item.sku or "", "barcode":item.barcode or "",
        "image_url": item.image_url, "image_license": item.image_license,
    }})


def _save_item(request, existing=None):
    organisation = request.workspace_organisation

    name = request.POST.get("name", "").strip()
    description = request.POST.get("description", "").strip()
    category_id = request.POST.get("category", "").strip()
    price_value = request.POST.get("selling_price", "").strip()

    apply_gst = request.POST.get("apply_gst") == "on"
    tax_rate_id = request.POST.get("hsn_sac_tax_rate", "").strip()
    packaging_value = request.POST.get("packaging_charge", "").strip()

    track_inventory = request.POST.get("track_inventory") == "on"
    stock_unit = request.POST.get("stock_unit", "unit").strip() or "unit"

    image_url = request.POST.get("image_url", "").strip()

    hsn_sac_source = request.POST.get("hsn_sac_source", "suggestion").strip()
    if hsn_sac_source not in (
        MenuItemHsnSacVerificationMaster.SOURCE_SUGGESTION,
        MenuItemHsnSacVerificationMaster.SOURCE_MANUAL,
    ):
        hsn_sac_source = MenuItemHsnSacVerificationMaster.SOURCE_MANUAL

    # ---------- Basic validation ----------
    if not name:
        return _form_error(request, "Please enter an item name.")

    if len(name) > 180:
        return _form_error(request, "Item name cannot exceed 180 characters.")

    if MenuItemMaster.objects.filter(
        organisation=organisation,
        name__iexact=name,
    ).exclude(pk=existing.pk if existing else None).exists():
        return _form_error(
            request,
            "An item with this name, SKU or barcode already exists in your organisation.",
        )

    try:
        selling_price = _parse_amount(price_value, "selling price")
    except ValidationError as exc:
        return _form_error(request, " ".join(exc.messages))

    # Category must belong to this organisation.
    if not category_id.isdecimal():
        return _form_error(request, "Please select a category.")

    category = MenuCategoryMaster.objects.filter(
        pk=int(category_id),
        organisation=organisation,
        ).filter(Q(is_active=True) | Q(pk=existing.category_id if existing else None)).first()

    if category is None:
        return _form_error(request, "The selected category is unavailable.")

    # ---------- GST ----------
    gst_settings = OrganisationGSTSettingsMaster.objects.filter(
        organisation=organisation,
    ).first()

    gst_enabled = bool(gst_settings and gst_settings.enable_gst_billing)

    tax_rate = None

    if apply_gst:
        if not gst_enabled:
            return _form_error(request, "GST billing is not enabled for this organisation.")

        if not tax_rate_id.isdecimal():
            return _form_error(request, "Please select an HSN/SAC tax rate.")

        tax_rate = get_available_hsn_sac_rates().filter(pk=int(tax_rate_id)).first()

        if tax_rate is None:
            return _form_error(
                request,
                "The selected HSN/SAC tax rate is unavailable or expired.",
            )
    elif not gst_enabled and existing and existing.apply_gst:
        # An organisation-wide pause should not erase the item's saved classification.
        apply_gst = existing.apply_gst
        tax_rate = existing.hsn_sac_tax_rate

    # ---------- Packaging ----------
    # Blank or zero means no packaging charge.

    item_packaging_charge = Decimal("0.00")

    if packaging_value:
        try:
            item_packaging_charge = _parse_amount(
                packaging_value,
                "packaging charge",
            )

        except ValidationError as exc:
            return _form_error(
                request,
                " ".join(exc.messages),
            )

    # ---------- Inventory ----------
    allowed_stock_units = {value for value, _ in MenuItemMaster.STOCK_UNIT_CHOICES}

    if stock_unit not in allowed_stock_units:
        return _form_error(request, "Please select a valid stock unit.")

    # ---------- Image ----------
    # Attribution comes from what the server showed this user in search
    # results, never from fields posted by the browser.
    image_fields = {
        "image_source_url": "",
        "image_creator": "",
        "image_creator_url": "",
        "image_license": "",
        "image_license_url": "",
    }

    if image_url:
        if not _is_https_url(image_url):
            return _form_error(request, "Invalid image URL.")

        candidate = request.session.get(IMAGE_SESSION_KEY, {}).get(image_url)

        if existing and image_url == existing.image_url:
            candidate = {"source_url": existing.image_source_url, "creator": existing.image_creator, "creator_url": existing.image_creator_url, "license": existing.image_license, "license_url": existing.image_license_url}

        if not candidate:
            return _form_error(
                request,
                "Please select an image from the search results, or remove the image.",
            )

        # Product cards use the provider’s small image. Attribution still links
        # to the original source, and saving an unchanged image keeps its URL.
        thumbnail_url = candidate.get("thumbnail_url") or ""
        if len(thumbnail_url) <= 1000 and _is_https_url(thumbnail_url):
            image_url = thumbnail_url

        image_fields = {
            "image_source_url": candidate.get("source_url", ""),
            "image_creator": (candidate.get("creator", "") or "")[:255],
            "image_creator_url": candidate.get("creator_url", ""),
            "image_license": (candidate.get("license", "") or "")[:80],
            "image_license_url": candidate.get("license_url", ""),
        }

    fields = dict(
        organisation=organisation,
        category=category,
        name=name,
        description=description,
        selling_price=selling_price,
        apply_gst=apply_gst,
        hsn_sac_tax_rate=tax_rate,
        packaging_charge=item_packaging_charge,
        image_url=image_url,
        track_inventory=track_inventory,
        stock_unit=stock_unit,
        **image_fields,
    )

    for key in ("sku", "barcode"):
        if key in request.POST:
            fields[key] = request.POST[key].strip().upper() or None
    item = existing or MenuItemMaster()
    old_rate_id = item.hsn_sac_tax_rate_id
    old_name = item.name
    old_description = item.description
    for field, value in fields.items():
        setattr(item, field, value)

    try:
        # Unique-name conflicts are handled by IntegrityError below so that
        # concurrent requests are also covered.
        item.full_clean(validate_constraints=False)

        with transaction.atomic():
            item.save()

            # The item must exist before its HSN/SAC decision is recorded.
            if gst_enabled and apply_gst and tax_rate and (not existing or old_rate_id != tax_rate.pk or old_name != name or old_description != description):
                verification = MenuItemHsnSacVerificationMaster(
                    item=item,
                    tax_rate=tax_rate,
                    verified_by=request.user,
                    search_term=f"{name} {description}".strip()[:500],
                    source=hsn_sac_source,
                )
                verification.full_clean()
                verification.save()

    except ValidationError as exc:
        return _form_error(request, " ".join(exc.messages))

    except IntegrityError:
        return _form_error(
            request,
            "An item with this name already exists in your organisation.",
        )

    return _form_success(request, f"{name} has been {'updated' if existing else 'added'} successfully.")


@require_POST
@workspace_required(permission="products.manage", require_outlet=False)
def toggle_item_status(request, item_id):
    """Activate or deactivate an item without deleting its history."""

    organisation = request.workspace_organisation

    item = MenuItemMaster.objects.filter(
        pk=item_id,
        organisation=organisation,
    ).first()

    next_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("main:items")

    if item is None:
        messages.error(request, "The item was not found.")
        return redirect(next_url)

    item.is_active = not item.is_active
    item.save(update_fields=["is_active", "updated_at"])

    status = "activated" if item.is_active else "deactivated"
    messages.success(request, f"{item.name} has been {status}.")

    return redirect(next_url)
