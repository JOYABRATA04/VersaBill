from functools import lru_cache
from hashlib import sha256
from xml.sax.saxutils import escape

from django.conf import settings
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.cache import add_never_cache_headers, get_conditional_response, patch_cache_control
from django.views.decorators.cache import cache_control
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_safe
from django.views.decorators.vary import vary_on_headers

from .seo import PAGES, indexable_pages, page_metadata, public_origin


def render_page(page, origin, indexable):
    # Static marketing pages contain no session-bound values or forms.
    content = render_to_string("public/" + PAGES[page][0], {
        "seo": page_metadata(page, origin, indexable),
    }).encode()
    return content, f'"{sha256(content).hexdigest()}"'


cached_page = lru_cache(maxsize=24)(render_page)


@gzip_page
@vary_on_headers('Accept-Encoding')
@require_safe
def marketing_page(request, page):
    origin = public_origin(request)
    indexed = page in indexable_pages()
    if settings.DEBUG:
        # Local navigation should pick up template edits and reach Django.
        content, _ = render_page(page, origin, indexed)
        response = HttpResponse(content)
        add_never_cache_headers(response)
        return response

    content, etag = cached_page(page, origin, indexed)
    response = HttpResponse(content, headers={"ETag": etag})
    response = get_conditional_response(request, etag=etag, response=response)
    patch_cache_control(response, public=True, max_age=300, s_maxage=300)
    return response


@cache_control(public=True, max_age=300)
@require_safe
def robots(request):
    lines = ["User-agent: *", "Disallow: /admin/", "Disallow: /main/", "Allow: /main/auth/$"]
    if indexable_pages():
        lines.append(f"Sitemap: {public_origin(request)}{reverse('public_sitemap')}")
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain; charset=utf-8")


@cache_control(public=True, max_age=300)
@require_safe
def sitemap(request):
    origin = public_origin(request)
    urls = "".join(f"<url><loc>{escape(origin + reverse(page))}</loc></url>" for page in indexable_pages())
    return HttpResponse(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + urls + "</urlset>\n",
        content_type="application/xml; charset=utf-8",
    )
