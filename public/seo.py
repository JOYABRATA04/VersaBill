import json
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse


PAGES = {
    "home": (
        "index.html", "Home", "Minty POS | Billing Software for Cafés, Restaurants & Shops",
        "Try a café checkout in Minty POS. Take orders, record cash, UPI or card payments, print thermal receipts and compare sales across outlets.",
    ),
    "about": (
        "about.html", "About Minty", "About Minty | POS for Retail, Cafés & Restaurants",
        "See how café and retail teams use Minty to set outlet prices, manage kitchen tickets, check payments and compare outlet sales.",
    ),
    "pricing": (
        "pricing.html", "Pricing", "Minty POS Pricing | 10-Day Free Trial & Subscription Quotes",
        "Try Minty POS free for 10 days. Set up a menu and test receipt printing, or request subscription pricing for your team and outlets.",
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
    graph = [{
        "@type": {"about": "AboutPage", "contact": "ContactPage"}.get(page, "WebPage"),
        "@id": url + "#page", "url": url, "name": title, "description": description,
        "inLanguage": "en-IN", "isPartOf": {"@id": home + "#website"},
    }]
    if page == "home":
        graph[0]["mainEntity"] = {"@id": home + "#software"}
        graph.extend([
            {"@type": "Organization", "@id": home + "#minty", "name": "Minty", "url": home, "logo": image},
            {"@type": "WebSite", "@id": home + "#website", "name": "Minty", "url": home,
             "publisher": {"@id": home + "#minty"}},
            {"@type": "SoftwareApplication", "@id": home + "#software", "name": "Minty",
             "url": home, "applicationCategory": "BusinessApplication", "operatingSystem": "Web browser",
             "featureList": ["Point of sale", "Split payments", "Thermal receipts",
                             "Kitchen tickets", "Outlet sales reports"],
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
