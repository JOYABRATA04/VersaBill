import json
import re
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse
from redis.exceptions import RedisError

from .marketing import cached_page
from .seo import PAGES


@override_settings(
    DEBUG=False,
    SECURE_SSL_REDIRECT=False,
    MINTY_PUBLIC_ORIGIN="https://minty.example",
    MINTY_PUBLIC_INDEXABLE=True,
    MINTY_PUBLIC_PRICING_INDEXABLE=False,
    STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class PublicPagesTests(SimpleTestCase):
    """Anonymous page rendering must stay independent of tenant and billing data."""

    def setUp(self):
        cached_page.cache_clear()
        self.addCleanup(cached_page.cache_clear)

    def test_page_metadata_and_indexing(self):
        for name in PAGES:
            with self.subTest(page=name):
                path = reverse(name)
                response = self.client.get(path)
                url = "https://minty.example" + path
                self.assertContains(response, f'<link rel="canonical" href="{url}">')
                self.assertContains(response, "<h1>", count=1)
                self.assertNotContains(response, "assets/img/product/")
                html = response.content.decode()
                data = re.search(r'<script type="application/ld\+json">(.*?)</script>', html)
                graph = json.loads(data.group(1))["@graph"]
                self.assertEqual(graph[0]["url"], url)
                robots = "index,follow" if name in ("home", "contact", "about") else "noindex,follow"
                self.assertContains(response, f'<meta name="robots" content="{robots}')

    def test_shared_footer_and_home_animations(self):
        for name in PAGES:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertContains(response, 'href="https://www.codefy.in/"', count=1)
                self.assertContains(response, 'class="bill-intro"', count=int(name == "home"))
                self.assertContains(response, 'id="day"', count=int(name == "home"))

    def test_public_contact_links(self):
        contacts = (
            ("tel:+919832399343", "+91 9832399343"),
            ("tel:+917679113359", "+91 7679113359"),
            ("mailto:codefywork@gmail.com", "codefywork@gmail.com"),
        )
        for name in PAGES:
            with self.subTest(page=name):
                html = self.client.get(reverse(name)).content.decode()
                menu = html.partition('id="publicNavigation"')[2].partition("</nav>")[0]
                footer = html.partition('<footer class="site-footer">')[2].partition("</footer>")[0]
                sections = [menu, footer]
                if name in ("contact", "privacy_policy", "terms_of_service"):
                    sections.append(html.partition("<main ")[2].partition("</main>")[0])
                for section in sections:
                    for href, label in contacts:
                        self.assertEqual(section.count(f'href="{href}"'), 1)
                        self.assertIn(f">{label}</a>", section)

    def test_crawl_controls(self):
        sitemap = reverse("public_sitemap")
        self.assertContains(self.client.get(reverse("public_robots")), "https://minty.example" + sitemap)
        tree = ElementTree.fromstring(self.client.get(sitemap).content)
        self.assertEqual(
            {loc.text for loc in tree.findall(".//{*}loc")},
            {"https://minty.example" + reverse(page) for page in ("home", "about", "contact")},
        )
        with override_settings(MINTY_PUBLIC_PRICING_INDEXABLE=True):
            self.assertContains(self.client.get(sitemap), reverse("pricing"))
        with override_settings(MINTY_PUBLIC_INDEXABLE=False):
            self.assertNotContains(self.client.get(sitemap), "<loc>")
            self.assertNotContains(self.client.get(reverse("public_robots")), "Sitemap:")

    def test_cache_and_static_demo(self):
        path = reverse("home")
        response = self.client.get(path)
        self.assertIn("public", response["Cache-Control"])
        self.assertEqual(self.client.get(path, HTTP_IF_NONE_MATCH=response["ETag"]).status_code, 304)
        for target in ("bill", "payment", "invoice", "printing"):
            self.assertContains(response, f'id="{target}"', count=1)
            self.assertContains(response, f'href="#{target}"')
        self.assertNotContains(response, "csrfmiddlewaretoken")
        self.assertNotContains(response, "navigator.bluetooth")

    @patch("public.marketing.rate_limit")
    def test_copiers_only_get_an_uncacheable_receipt(self, limit):
        for name in PAGES:
            with self.subTest(page=name):
                path = reverse(name)
                response = self.client.get(
                    path, HTTP_USER_AGENT="Mozilla/4.0 (compatible; HTTrack 3.0)",
                    HTTP_IF_NONE_MATCH="*", HTTP_ACCEPT_ENCODING="gzip",
                )
                self.assertContains(response, "COPY RECEIPT", status_code=403)
                self.assertIn("text/plain", response["Content-Type"])
                self.assertIn("no-store", response["Cache-Control"])
                self.assertIn("private", response["Cache-Control"])
                self.assertIn("noindex", response["X-Robots-Tag"])
                self.assertNotIn("ETag", response)
                self.assertFalse(response.cookies)
                head = self.client.head(path, HTTP_USER_AGENT="SiteSucker/5")
                self.assertEqual((head.status_code, head.content), (403, b""))
        self.assertEqual(cached_page.cache_info().misses, 0)
        for name in ("public_robots", "public_sitemap"):
            self.assertEqual(self.client.get(reverse(name), HTTP_USER_AGENT="Scrapy/2").status_code, 200)
        limit.assert_not_called()

    @patch("public.marketing.rate_limit")
    def test_search_and_browser_cache_unchanged(self, limit):
        path = reverse("home")
        page = self.client.get(path, HTTP_USER_AGENT="Mozilla/5.0")
        for agent in ("Googlebot/2.1", "bingbot/2.0", "DuckDuckBot/1.1", "facebookexternalhit/1.1"):
            response = self.client.get(path, HTTP_USER_AGENT=agent)
            self.assertEqual(response.content, page.content)
            self.assertNotIn("user-agent", response.get("Vary", "").lower())
            response = self.client.get(path, HTTP_USER_AGENT=agent, HTTP_IF_NONE_MATCH=page["ETag"])
            self.assertEqual(response.status_code, 304)
        limit.assert_not_called()

    @override_settings(CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "security": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "public-test"},
    }, TRUSTED_CLIENT_IP_PROXIES=[])
    @patch("main.request_limits.timezone")
    def test_script_burst_limit_shared_across_pages(self, clock):
        clock.now.return_value.timestamp.return_value = 120
        client = Client(HTTP_USER_AGENT="curl/8", REMOTE_ADDR="192.0.2.1")
        for i in range(12):
            self.assertEqual(client.get(reverse("home"), {"n": i}).status_code, 200)
        response = client.get(reverse("contact"), HTTP_USER_AGENT="Wget/1", HTTP_X_REAL_IP="192.0.2.2")
        self.assertContains(response, "COPY RECEIPT", status_code=429)
        self.assertEqual(response["Retry-After"], "60")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(client.get("/", HTTP_USER_AGENT="Mozilla/5.0").status_code, 200)
        self.assertEqual(client.get("/", REMOTE_ADDR="192.0.2.2").status_code, 200)
        clock.now.return_value.timestamp.return_value += 60
        self.assertEqual(client.get("/").status_code, 200)

    @patch("public.marketing.rate_limit", side_effect=RedisError)
    def test_public_cache_outage(self, limit):
        self.assertEqual(self.client.get("/", HTTP_USER_AGENT="python-requests/2").status_code, 200)
        self.assertEqual(self.client.get("/", HTTP_USER_AGENT="HTTrack").status_code, 403)
        limit.assert_called_once()

    def test_server_files_are_not_public(self):
        for path in ("/.env", "/.git/config", "/VirsaBill/settings.py", "/public/views.py",
                     "/public/templates/public/base.html", "/static/VirsaBill/settings.py"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_contact_subject_and_cache(self):
        path = reverse("contact")
        for subject in ("pricing", "demo"):
            response = self.client.get(path, {"subject": subject})
            self.assertEqual(response.context["form"]["subject"].value(), subject)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertContains(response, "csrfmiddlewaretoken")
        response = self.client.get(path, {"subject": "<script>bad()</script>"})
        self.assertNotContains(response, "bad()")
        self.assertFalse(response.context["form"]["subject"].value())

    @patch("public.views.save_contact_enquiry")
    @patch("public.views.contact_rate_limited", return_value=False)
    def test_contact_requires_csrf_and_consent(self, limit, save):
        path = reverse("contact")
        client = Client(enforce_csrf_checks=True)
        response = client.get(path)
        data = {
            "submission_id": str(uuid4()), "name": "Demo", "email": "demo@example.org",
            "business": "restaurant", "subject": "demo", "message": "Please show the POS.",
        }
        self.assertEqual(client.post(path, data).status_code, 403)
        data["csrfmiddlewaretoken"] = str(response.context["csrf_token"])
        self.assertEqual(client.post(path, data).status_code, 400)
        save.assert_not_called()
        data["consent"] = "on"
        response = client.post(path, data, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 201)
        limit.assert_called_once()
        save.assert_called_once()
        self.assertNotEqual(response.json()["submission_id"], data["submission_id"])
