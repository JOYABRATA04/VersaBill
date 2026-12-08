import json
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse


PAGES = {
    "home": (
        "index.html", "Home", "Minty | POS & Billing Software for Shops and Restaurants",
        "Run counter billing, orders, kitchen workflows and sales reporting in Minty. Explore POS software for shops, cafés and restaurants with a 10-day trial.",
    ),
    "about": (
        "about.html", "About Minty", "About Minty | POS for Retail, Cafés & Restaurants",
        "See how Minty brings point of sale, order management, kitchen operations and reporting into one workspace for retail and hospitality teams.",
    ),
    "pricing": (
        "pricing.html", "Pricing", "Minty Pricing | POS Plans & 10-Day Trial",
        "Compare Minty plan options for single counters, growing teams and multiple outlets. Explore the 10-day free trial and contact Minty about your needs.",
    ),
    "contact": (
        "contact.html", "Contact", "Contact Minty | POS Demo & Sales Enquiries",
        "Ask Minty about POS billing, plan options or getting started. Tell us about your business and request a product demonstration.",
    ),
    "privacy_policy": (
        "privacy-policy.html", "Privacy policy", "Minty Privacy Policy",
        "Read Minty’s privacy policy for the website and billing workspace, including how to contact Minty about your information.",
    ),
    "terms_of_service": (
        "terms.html", "Terms of service", "Minty Terms of Service",
        "Read the terms for using the Minty website and POS billing workspace, including account and service conditions.",
    ),
}


def public_origin(request):
    origin = settings.MINTY_PUBLIC_ORIGIN.rstrip("/")
    if not origin:
        return request.build_absolute_uri("/").rstrip("/")
    parts = urlsplit(origin)
    if (
        parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
        or parts.path or parts.query or parts.fragment or any(char.isspace() for char in origin)
    ):
        raise ImproperlyConfigured("MINTY_PUBLIC_ORIGIN must be a full origin without a path.")
    return origin


def indexable_pages():
    if not settings.MINTY_PUBLIC_INDEXABLE:
        return ()
    pages = ("home", "about", "contact")
    return pages + ("pricing",) if settings.MINTY_PUBLIC_PRICING_INDEXABLE else pages


def page_metadata(page, origin, indexable):
    _, label, title, description = PAGES[page]
    url = origin + reverse(page)
    home = origin + reverse("home")
    image = origin + static("assets/img/minty-logo.jpeg")
    graph = []
    if page == "home":
        graph.extend([
            {"@type": "Organization", "@id": home + "#minty", "name": "Minty", "url": home, "logo": image},
            {"@type": "WebSite", "@id": home + "#website", "name": "Minty", "url": home,
             "publisher": {"@id": home + "#minty"}},
            {"@type": "SoftwareApplication", "@id": home + "#software", "name": "Minty",
             "url": home, "applicationCategory": "BusinessApplication", "operatingSystem": "Web browser",
             "description": description, "publisher": {"@id": home + "#minty"}},
        ])
    else:
        graph.append({
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": home},
                {"@type": "ListItem", "position": 2, "name": label, "item": url},
            ],
        })
    data = json.dumps({"@context": "https://schema.org", "@graph": graph}, ensure_ascii=True)
    return {
        "page": page, "title": title, "description": description, "url": url, "image": image,
        "display_host": urlsplit(origin).netloc, "indexable": indexable,
        "json_ld": data.replace("<", "\\u003C").replace(">", "\\u003E").replace("&", "\\u0026"),
    }
