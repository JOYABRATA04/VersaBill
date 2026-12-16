import json
import re
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree

from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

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
