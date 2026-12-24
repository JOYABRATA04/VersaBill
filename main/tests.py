from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from datetime import timedelta
from decimal import Decimal

from .access_control import can_switch_outlets, organisation_scope_active


class OpenverseSearchTests(SimpleTestCase):
    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_repeated_gateway_timeouts_open_a_shared_cooldown(self):
        from django.core.cache import cache
        from .item_management import OpenverseUnavailable, _search_openverse_images

        cache.clear()
        self.addCleanup(cache.clear)
        with patch.dict("os.environ", {"OPENVERSE_API_TOKEN": ""}):
            with patch("main.item_management.requests.get", return_value=Mock(status_code=504)) as get:
                with self.assertLogs("main.item_management", level="WARNING") as logged:
                    with self.assertRaises(OpenverseUnavailable):
                        _search_openverse_images("Pan Fried Momo")
                    with self.assertRaises(OpenverseUnavailable):
                        _search_openverse_images("Tea")
                self.assertEqual(get.call_count, 2)
                self.assertEqual(len(logged.records), 1)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_rejected_token_falls_back_and_is_skipped_on_next_search(self):
        from django.core.cache import cache
        from .item_management import _search_openverse_images

        rejected = Mock(status_code=401)
        accepted = Mock(status_code=200)
        accepted.json.return_value = {"results": [{
            "title": "Pan Fried Momo",
            "url": "https://example.com/momo.jpg",
            "foreign_landing_url": "https://example.com/momo",
            "license": "cc0",
        }]}
        cache.clear()
        self.addCleanup(cache.clear)
        with patch.dict("os.environ", {"OPENVERSE_API_TOKEN": "test-rejected-token"}):
            with patch("main.item_management.requests.get", side_effect=[rejected, accepted, accepted]) as get:
                with self.assertLogs("main.item_management", level="WARNING"):
                    self.assertEqual(_search_openverse_images("Pan Fried Momo")[0]["title"], "Pan Fried Momo")
                self.assertEqual(_search_openverse_images("Pan Fried Momo")[0]["title"], "Pan Fried Momo")

        first, retry, next_search = [call.kwargs for call in get.call_args_list]
        self.assertIn("Authorization", first["headers"])
        self.assertNotIn("Authorization", retry["headers"])
        self.assertNotIn("Authorization", next_search["headers"])
        self.assertEqual(first["params"]["q"], retry["params"]["q"])
        self.assertEqual(first["params"]["page_size"], 30)
        self.assertLessEqual(retry["params"]["page_size"], 20)
        self.assertLessEqual(next_search["params"]["page_size"], 20)
        self.assertTrue(callable(retry["auth"]))
        self.assertFalse(retry["allow_redirects"])

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_food_alias_search_falls_back_to_the_next_alias(self):
        from .item_management import _search_openverse_images

        empty = Mock(status_code=200)
        empty.json.return_value = {"results": [{
            "title": "Comic Market Day 2: Taiga Momo",
            "url": "https://example.com/cosplay.jpg",
            "foreign_landing_url": "https://example.com/cosplay",
            "license": "cc0",
        }]}
        match = Mock(status_code=200)
        match.json.return_value = {"results": [{
            "title": "Momo dumplings",
            "url": "https://example.com/momo.jpg",
            "foreign_landing_url": "https://example.com/momo",
            "license": "cc0",
        }]}
        with patch.dict("os.environ", {"OPENVERSE_API_TOKEN": ""}):
            with patch("main.item_management.requests.get", side_effect=[empty, match]) as get:
                self.assertEqual(_search_openverse_images("Momo")[0]["title"], "Momo dumplings")

        self.assertEqual([call.kwargs["params"]["q"] for call in get.call_args_list], ["momo dumplings", "steamed momo"])


class OutletSwitchPermissionTests(SimpleTestCase):
    def test_standard_management_roles_can_switch(self):
        for role in ("owner", "admin", "manager"):
            with self.subTest(role=role):
                self.assertTrue(can_switch_outlets(SimpleNamespace(role=SimpleNamespace(code=role))))

    @patch("main.access_control.has_permission")
    def test_other_roles_require_switch_permission(self, has_permission):
        membership = SimpleNamespace(role=SimpleNamespace(code="cashier"))
        has_permission.return_value = False
        self.assertFalse(can_switch_outlets(membership))
        has_permission.return_value = True
        self.assertTrue(can_switch_outlets(membership))
        has_permission.assert_called_with(membership, "outlets.switch")

    def test_missing_membership_cannot_switch(self):
        self.assertFalse(can_switch_outlets(None))


class OrganisationScopeTests(SimpleTestCase):
    def test_scope_requires_owner_same_organisation_and_multiple_outlets(self):
        from unittest.mock import Mock
        membership = SimpleNamespace(organisation_id=4, role=SimpleNamespace(code="owner"))
        request = SimpleNamespace(session={"workspace_scope_organisation_id": 4})
        outlets = Mock()
        outlets.count.return_value = 2
        self.assertTrue(organisation_scope_active(request, membership, outlets))
        membership.role.code = "manager"
        self.assertFalse(organisation_scope_active(request, membership, outlets))
        membership.role.code = "owner"
        request.session["workspace_scope_organisation_id"] = 5
        self.assertFalse(organisation_scope_active(request, membership, outlets))
        request.session["workspace_scope_organisation_id"] = 4
        outlets.count.return_value = 1
        self.assertFalse(organisation_scope_active(request, membership, outlets))
        self.assertNotIn("workspace_scope_organisation_id", request.session)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class WorkspaceScopeIntegrationTests(TestCase):
    def setUp(self):
        from .models import (UserMaster, OrganisationMaster, OutletMaster, RoleMaster,
            OrganisationMembershipMaster, UserOutletAssignmentMaster, PermissionMaster,
            SubscriptionMaster, MenuCategoryMaster, MenuItemMaster, InventoryStockBalanceMaster,
            CouponMaster)
        self.org = OrganisationMaster.objects.create(name="Test organisation")
        self.a = OutletMaster.objects.create(organisation=self.org, name="Outlet A")
        self.b = OutletMaster.objects.create(organisation=self.org, name="Outlet B")
        owner_role = RoleMaster.objects.create(organisation=self.org, name="Owner", code="owner")
        staff_role = RoleMaster.objects.create(organisation=self.org, name="Staff", code="staff")
        for code in ("dashboard.view", "staff.manage", "inventory.view", "products.view"):
            permission = PermissionMaster.objects.create(code=code, name=code, module="Test")
            owner_role.permissions.add(permission)
        self.owner = UserMaster.objects.create_user(username="owner", phone_number="1111111111")
        self.membership = OrganisationMembershipMaster.objects.create(organisation=self.org, user=self.owner, role=owner_role)
        for number, outlet in (("2222222222", self.a), ("3333333333", self.b)):
            user = UserMaster.objects.create_user(username=number, phone_number=number, first_name="User" + number[0])
            member = OrganisationMembershipMaster.objects.create(organisation=self.org, user=user, role=staff_role)
            UserOutletAssignmentMaster.objects.create(membership=member, outlet=outlet)
        SubscriptionMaster.objects.create(organisation=self.org, ends_at=timezone.now() + timedelta(days=10))
        category = MenuCategoryMaster.objects.create(organisation=self.org, name="Food")
        item = MenuItemMaster.objects.create(organisation=self.org, category=category, name="Tracked", selling_price=1, track_inventory=True)
        InventoryStockBalanceMaster.objects.create(item=item, outlet=self.a, quantity_on_hand=Decimal("3"))
        InventoryStockBalanceMaster.objects.create(item=item, outlet=self.b, quantity_on_hand=Decimal("7"))
        for name, outlet in (("Coupon A", self.a), ("Coupon B", self.b)):
            coupon = CouponMaster.objects.create(organisation=self.org, name=name, discount_value=1, valid_from=timezone.now(), valid_until=timezone.now()+timedelta(days=1))
            coupon.applicable_outlets.add(outlet)
        self.client.force_login(self.owner)
        session = self.client.session
        session["active_membership_id"] = self.membership.pk
        session["active_outlet_id"] = self.a.pk
        session.save()

    _auth_caches = {
        name: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": f"test-auth-{name}"}
        for name in ("default", "security")
    }

    def test_owner_profile_category_and_legacy_value(self):
        from .models import OrganisationMaster

        url = reverse("main:organisation-settings")
        self.org.business_category = "Old coffee shop"
        self.org.save(update_fields=["business_category"])
        response = self.client.get(url)
        self.assertContains(response, '<select name="business_category"')
        self.assertTrue(response.context["form"].fields["business_category"].disabled)
        self.assertContains(response, "Old coffee shop (existing)")
        data = {"name": self.org.name, "business_category": "Restaurant"}
        # Read-only fields ignore tampered values.
        self.assertRedirects(self.client.post(url, {**data, "email": "other@example.com"}), url)
        self.org.refresh_from_db()
        self.assertEqual(self.org.business_category, "Old coffee shop")
        self.assertEqual(self.org.email, "")

    def _auth_request(self, action, code="", **extra):
        return self.client.post(reverse("main:authenticator"),
            {"action": action, "code": code, **extra}, content_type="application/json")

    def _workspace_code(self):
        from django.core import mail
        from .request_limits import security_cache
        import re

        security_cache.clear()
        self.owner.login_email = "owner@example.com"
        self.owner.save(update_fields=["login_email"])
        response = self._auth_request("send_email", email="other@example.com")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox[-1].to, [self.owner.login_email])
        self.assertNotIn("email_otp_challenge", self.client.session)
        self.assertTrue(self._auth_request("status").json()["email_pending"])
        self.assertEqual(self._auth_request("send_email").status_code, 429)
        return re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()

    @override_settings(CACHES=_auth_caches)
    def test_authenticator_email_setup_and_replacement(self):
        import pyotp
        status = self._auth_request("status").json()
        self.assertFalse(status["verified"] or status["enrolled"] or status["email_recent"])
        self.assertEqual(self._auth_request("prepare").json()["code"], "email_required")
        code = self._workspace_code()
        first_key = self.client.session.session_key
        self.assertEqual(self._auth_request("verify_email", "invalid").status_code, 400)
        self.assertFalse(self._auth_request("status").json()["verified"])
        self.assertTrue(self._auth_request("verify_email", code).json()["verified"])
        self.assertNotEqual(first_key, self.client.session.session_key)
        self.assertEqual(self._auth_request("verify_email", code).status_code, 409)
        setup = self._auth_request("prepare").json()
        self.assertTrue(setup["qr"].startswith("data:image/png;base64,"))
        totp = pyotp.TOTP(setup["secret"]).now()
        codes = self._auth_request("confirm", totp).json()["recovery_codes"]
        self.assertTrue(self._auth_request("status").json()["can_replace"])
        self.assertEqual(self._auth_request("verify", totp).status_code, 400)
        session = self.client.session
        session["otp_verified_at"] -= 901
        session.save()
        self.assertEqual(self._auth_request("prepare").json()["code"], "email_required")
        code = self._workspace_code()
        status = self._auth_request("verify_email", code).json()
        self.assertTrue(status["enrolled"] and status["email_recent"])
        self.assertFalse(status["verified"] or status["can_replace"])
        self.assertEqual(self._auth_request("prepare").json()["code"], "authenticator_required")
        self.assertEqual(self._auth_request("verify", codes[0]).status_code, 200)
        self.assertEqual(self._auth_request("verify", codes[0]).status_code, 400)
        replacement = self._auth_request("prepare").json()
        self.assertNotEqual(replacement["secret"], setup["secret"])
        result = self._auth_request("confirm", pyotp.TOTP(replacement["secret"]).now())
        self.assertEqual(len(result.json()["recovery_codes"]), 8)
        from .request_limits import security_cache
        security_cache.clear()
        self.assertEqual(self._auth_request("verify", codes[1]).status_code, 400)

    @override_settings(CACHES=_auth_caches)
    def test_authenticator_email_scope_expiry_and_lockout(self):
        code = self._workspace_code()
        session = self.client.session
        session["workspace_email_challenge"]["scope"][1] += 1
        session.save()
        self.assertEqual(self._auth_request("verify_email", code).status_code, 409)
        code = self._workspace_code()
        session = self.client.session
        session["workspace_email_challenge"]["expires_at"] = 0
        session.save()
        self.assertEqual(self._auth_request("verify_email", code).status_code, 409)
        code = self._workspace_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            self.assertEqual(self._auth_request("verify_email", wrong).status_code, 400)
        self.assertEqual(self._auth_request("verify_email", wrong).status_code, 429)
        self.assertNotEqual(self._auth_request("verify_email", code).status_code, 200)
        self.assertFalse(self._auth_request("status").json()["verified"])
        self.client.logout()
        self.assertEqual(self._auth_request("send_email").status_code, 401)

    @override_settings(CACHES=_auth_caches)
    def test_authenticator_login_code_still_works(self):
        from django.core import mail
        from .request_limits import security_cache
        import re

        security_cache.clear()
        self.owner.login_email = "owner@example.com"
        self.owner.save(update_fields=["login_email"])
        self.client.logout()
        response = self.client.post(reverse("main:request_otp"),
            {"email": self.owner.login_email, "consent": True}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("workspace_email_challenge", self.client.session)
        code = re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()
        response = self.client.post(reverse("main:verify_otp"), {"code": code}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._auth_request("status").json()["verified"])

    def switch(self, payload):
        import json
        return self.client.post(reverse("main:switch_outlet"), data=json.dumps(payload), content_type="application/json")

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_imported_restaurant_menu(self):
        from pathlib import Path
        from django.core.management import call_command
        from .models import HsnSacMaster, HsnSacTaxRateMaster, PermissionMaster
        path = str(Path(__file__).resolve().parents[1] / "minty_restaurant_service.csv")
        self.membership.role.permissions.add(PermissionMaster.objects.create(
            code="products.manage", name="Items", module="Test"))
        self.org.business_category = "Restaurant & Café"
        self.org.save(update_fields=["business_category"])
        call_command("import_verified_hsn", path)
        self.assertFalse(HsnSacMaster.objects.filter(code="996331").exists())
        for _ in range(2):
            call_command("import_verified_hsn", path, apply=True)
        rate = HsnSacTaxRateMaster.objects.get(hsn_sac__code="996331")
        self.assertEqual(rate.gst_rate, 5)
        keywords = rate.hsn_sac.search_keywords
        self.assertEqual(len(keywords), len(set(keywords)))
        def codes(q):
            payload = self.client.get(reverse("main:search_hsn_sac"), {"q": q, "name": q}).json()
            return [row["code"] for row in payload["results"]]
        for q in ("Black Coffee", "Large Cold Brew", "Filter Coffee", "Butter Chicken",
                  "Kosha Mangsho", "Paneer Butter Masala", "Rasmalai", "Masala Dosa"):
            self.assertEqual(codes(q), ["996331"], q)
        for q in ("Packaged coffee", "Frozen butter chicken", "Beer", "Coffee machine",
                  "Coffee beans", "Rum coffee", "Filter coffee powder", "Bottled juice"):
            self.assertNotIn("996331", codes(q), q)
        self.org.business_category = "Retail & Grocery"
        self.org.save(update_fields=["business_category"])
        self.assertEqual(codes("Butter Chicken"), [])

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_cafe_service_suggestion_requires_confirmation_and_current_rate(self):
        from .models import (HsnSacMaster, HsnSacTaxRateMaster, MenuItemMaster,
                             MenuItemHsnSacVerificationMaster, OrganisationGSTSettingsMaster,
                             PermissionMaster)
        permission = PermissionMaster.objects.create(code="products.manage", name="Items", module="Test")
        self.membership.role.permissions.add(permission)
        OrganisationGSTSettingsMaster.objects.create(organisation=self.org)
        self.org.business_category = "Restaurant & Café"
        self.org.save(update_fields=["business_category"])
        url = reverse("main:search_hsn_sac")
        search = {"q": "Black Coffee", "name": "Black Coffee"}
        with patch("main.classification_lookup.online_candidates") as remote:
            missing = self.client.get(url, search).json()
            self.assertEqual(missing["results"], [])
            self.assertIn("996331", missing["message"])
            remote.assert_not_called()

        service = HsnSacMaster.objects.create(code="996331", classification_type="services",
                                               description="Restaurant service")
        rate = HsnSacTaxRateMaster.objects.create(hsn_sac=service, gst_rate=5,
                                                  effective_from=timezone.localdate())
        for params in (search, {"q": "Black Coffee made from beans", "name": "Black Coffee"},
                       {"q": "Iced Latte"}, {"q": "996331"}, {"q": "Masala chai"}):
            self.assertEqual(self.client.get(url, params).json()["results"][0]["id"], rate.pk)
        for q in ("packaged coffee", "coffee powder", "coffee machine", "coffee beans"):
            self.assertEqual(self.client.get(url, {"q": q}).json()["results"], [])

        item = MenuItemMaster.objects.get(organisation=self.org)
        edit = reverse("main:edit_item", args=[item.pk])
        self.assertFalse(item.apply_gst)
        payload = {"name": "Black Coffee", "selling_price": "100", "category": item.category_id,
                   "apply_gst": "on", "hsn_sac_tax_rate": rate.pk}
        ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
        self.assertTrue(self.client.post(edit, payload, **ajax).json()["success"])
        item.refresh_from_db()
        self.assertEqual(item.hsn_sac_tax_rate_id, rate.pk)
        self.assertTrue(MenuItemHsnSacVerificationMaster.objects.filter(
            item=item, tax_rate=rate, verified_by=self.owner).exists())
        self.org.business_category = "Retail & Grocery"
        self.org.save(update_fields=["business_category"])
        self.assertEqual(self.client.get(url, search).json()["results"], [])
        rate.is_active = False
        rate.save()
        self.assertEqual(self.client.get(url, {"q": "996331"}).json()["results"], [])
        self.assertEqual(self.client.post(edit, payload, **ajax).status_code, 400)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_classification_search_and_tax_mode(self):
        from .models import (HsnSacMaster, HsnSacTaxRateMaster, MenuItemMaster, PermissionMaster)
        for code in ("products.manage", "settings.manage"):
            self.membership.role.permissions.add(PermissionMaster.objects.create(code=code, name=code, module="Test"))
        today = timezone.localdate()
        tax, search = reverse("main:tax"), reverse("main:search_hsn_sac")
        item = MenuItemMaster.objects.get(organisation=self.org)
        self.assertNotContains(self.client.get(tax), "categorySuggestionForm")
        query = {"q": "Lehenga", "name": "Lehenga"}
        with patch("main.classification_lookup.online_candidates", return_value=([], "Offline")) as online:
            local = self.client.get(search, query).json()
            online.assert_not_called()
            self.assertFalse(local["results"])
            self.assertEqual({r["code"] for r in local["unverified_results"]}, {"6104", "6204"})
            fallback = self.client.get(search, {**query, "references": 1}).json()
            self.assertEqual(fallback["unverified_results"], local["unverified_results"])
        code = HsnSacMaster.objects.create(code="6204", classification_type="goods", description="Woven skirts")
        rate = HsnSacTaxRateMaster.objects.create(hsn_sac=code, gst_rate=5, effective_from=today)
        for name in ("Lehenga", "Bridal lehnga", "woven skirt", "6204"):
            result = self.client.get(search, {"q": name, "name": name}).json()["results"][0]
            self.assertEqual(result["id"], rate.pk)
        for name in ("Knitted lehenga", "Lehenga choli set", "Unstitched lehenga material"):
            self.assertFalse(self.client.get(search, {"q": name}).json()["results"])
        settings = dict(action="save_billing_preferences", enable_gst_billing="on",
                        enable_non_gst_billing="on", default_billing_mode="gst", price_mode="exclusive")
        self.client.post(tax, settings)
        item.refresh_from_db()
        self.assertFalse(item.apply_gst)
        item.selling_price, item.apply_gst, item.hsn_sac_tax_rate = 100, True, rate
        item.save()

        def price():
            return self.client.get(reverse("main:items")).context["items"][0].price_details

        self.assertEqual(price()["final_price"], Decimal("105.00"))
        self.client.post(tax, {**settings, "default_billing_mode": "non_gst"})
        self.assertEqual(price()["default_price"], Decimal("100.00"))
        self.assertEqual(price()["final_price"], Decimal("105.00"))
        self.client.post(tax, {**settings, "price_mode": "inclusive"})
        self.assertEqual(price()["gst_amount"], Decimal("4.76"))
        rate.is_active = False
        rate.save()
        self.assertTrue(price()["rate_missing"])
        new = HsnSacTaxRateMaster.objects.create(hsn_sac=code, gst_rate=12, effective_from=today-timedelta(days=1))
        self.assertEqual(price()["gst_rate"], Decimal("12"))
        self.assertEqual(self.client.get(search, query).json()["results"][0]["id"], new.pk)
        item.refresh_from_db()
        self.assertEqual(item.hsn_sac_tax_rate_id, rate.pk)

    def test_pos_quote_uses_item_tax_coupon_and_configured_payments(self):
        import json
        from .models import (PermissionMaster, MenuItemMaster, HsnSacMaster, HsnSacTaxRateMaster,
                             CouponMaster, CouponCodeMaster, OrganisationPaymentTypeMaster,
                             GSTRegistrationMaster, OrganisationGSTSettingsMaster, OutletGSTRegistrationMaster)
        permission = PermissionMaster.objects.create(code="pos.use", name="POS", module="POS")
        self.membership.role.permissions.add(permission)
        untaxed = MenuItemMaster.objects.get(organisation=self.org, name="Tracked")
        classification = HsnSacMaster.objects.create(code="9983", classification_type="services", description="Food")
        rate = HsnSacTaxRateMaster.objects.create(hsn_sac=classification, gst_rate=Decimal('10'), effective_from=timezone.localdate())
        registration = GSTRegistrationMaster.objects.create(
            organisation=self.org, gstin="27ABCDE1234F1Z2", legal_name="Test company",
            registered_address="Test address", state_name="Maharashtra",
        )
        OutletGSTRegistrationMaster.objects.create(organisation=self.org, outlet=self.a, gst_registration=registration)
        self.a.default_gst_registration = registration
        self.a.save(update_fields=["default_gst_registration"])
        OrganisationGSTSettingsMaster.objects.create(organisation=self.org)
        taxed = MenuItemMaster.objects.create(organisation=self.org, category=untaxed.category, name="Taxed", selling_price=Decimal('100'), apply_gst=True, hsn_sac_tax_rate=rate)
        coupon = CouponMaster.objects.create(organisation=self.org, name="Ten", discount_value=10, recommend_in_pos=True,
            per_customer_limit=None, valid_from=timezone.now()-timedelta(days=1), valid_until=timezone.now()+timedelta(days=1))
        CouponCodeMaster.objects.create(organisation=self.org, coupon=coupon, code="TEN")
        OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="My counter cash", category="cash")
        page = self.client.get(reverse('main:pos'))
        self.assertContains(page, 'My counter cash')
        payload = {'outlet_id': self.a.pk, 'items': [{'id': untaxed.pk, 'quantity': 1}, {'id': taxed.pk, 'quantity': 1}], 'code': 'TEN', 'customer': '1234567890'}
        response = self.client.post(reverse('main:pos_quote'), json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['discount'], '10.10')
        self.assertEqual(response.json()['tax'], '9.00')
        self.assertEqual(response.json()['total'], '99.90')
        baseline = self.client.post(reverse('main:pos_quote'), json.dumps({**payload, 'code': ''}),
            content_type='application/json')
        self.assertEqual(baseline.status_code, 200)
        self.assertIn('no-store', baseline['Cache-Control'])
        offer = baseline.json()['recommendation']
        self.assertEqual(offer['code'], 'TEN')
        self.assertEqual(Decimal(offer['savings']), Decimal(baseline.json()['total']) - Decimal(response.json()['total']))
        self.assertEqual(offer["discount"], "10.10")
        stale = self.client.get(reverse('main:pos_products'), {'outlet_id': self.b.pk})
        self.assertEqual(stale.status_code, 409)
        payload['code'] = 'INVALID'
        self.assertEqual(self.client.post(reverse('main:pos_quote'), json.dumps(payload), content_type='application/json').status_code, 400)

    def test_coupon_reprices_gst_through_checkout(self):
        import uuid
        from .models import (PermissionMaster, MenuItemMaster, HsnSacMaster, HsnSacTaxRateMaster,
                             CouponMaster, CouponCodeMaster, OrganisationPaymentTypeMaster, InvoiceMaster,
                             GSTRegistrationMaster, OrganisationGSTSettingsMaster, OutletGSTRegistrationMaster)

        self.membership.role.permissions.add(PermissionMaster.objects.create(code="pos.use", name="POS", module="POS"))
        reg = GSTRegistrationMaster.objects.create(
            organisation=self.org, gstin="27ABCDE1234F1Z2", legal_name="Shop",
            registered_address="Test street", state_name="Maharashtra")
        OutletGSTRegistrationMaster.objects.create(organisation=self.org, outlet=self.a, gst_registration=reg)
        self.a.default_gst_registration = reg
        self.a.save(update_fields=["default_gst_registration"])
        prefs = OrganisationGSTSettingsMaster.objects.create(organisation=self.org)
        code = HsnSacMaster.objects.create(code="1234", classification_type="goods", description="Test")
        rate = HsnSacTaxRateMaster.objects.create(hsn_sac=code, gst_rate=5, effective_from=timezone.localdate())
        item = MenuItemMaster.objects.create(organisation=self.org, category=self.org.menu_categories.first(),
            name="Test product", selling_price=100, apply_gst=True, hsn_sac_tax_rate=rate)
        coupon = CouponMaster.objects.create(organisation=self.org, name="Ten", discount_value=10,
            per_customer_limit=None, valid_from=timezone.now()-timedelta(days=1), valid_until=timezone.now()+timedelta(days=1))
        CouponCodeMaster.objects.create(organisation=self.org, coupon=coupon, code="TEN")
        cash = OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="Cash", category="cash")
        payload = dict(outlet_id=self.a.pk, mode="walk_in", items=[dict(id=item.pk, quantity=1)], compact=True)

        def quote(**extra):
            return self.client.post(reverse("main:pos_quote"), {**payload, **extra}, content_type="application/json").json()

        self.assertEqual(quote()["tax"], "5.00")
        prefs.price_mode = "inclusive"
        prefs.save()
        inclusive = quote(code="TEN")
        self.assertEqual((inclusive["taxable_value"], inclusive["tax"], inclusive["total"]), ("85.71","4.29","90.00"))
        prefs.price_mode = "exclusive"
        prefs.save()
        net = quote(code="TEN")
        self.assertEqual((net["discount"], net["taxable_value"], net["tax"], net["total"]),
                         ("10.00", "90.00", "4.50", "94.50"))
        # A coupon restricted to one item must not reduce the other GST band.
        other_code = HsnSacMaster.objects.create(code="5678", classification_type="goods", description="Other")
        other_rate = HsnSacTaxRateMaster.objects.create(hsn_sac=other_code, gst_rate=18, effective_from=timezone.localdate())
        other = MenuItemMaster.objects.create(organisation=self.org, category=item.category, name="Other",
            selling_price=100, apply_gst=True, hsn_sac_tax_rate=other_rate)
        coupon.item_scope = CouponMaster.SCOPE_ITEMS
        coupon.save()
        coupon.applicable_items.add(item)
        mixed = quote(code="TEN", items=payload["items"] + [dict(id=other.pk, quantity=1)])
        self.assertEqual((mixed["discount"], mixed["tax"], mixed["total"]), ("10.00", "22.50", "212.50"))
        coupon.item_scope = CouponMaster.SCOPE_CATEGORIES
        coupon.save()
        coupon.applicable_categories.add(item.category)
        self.assertEqual(quote(code="TEN")["tax"], "4.50")
        self.assertEqual(quote()["tax"], "5.00")
        sale = dict(payload, id=str(uuid.uuid4()), code="TEN", quote_fingerprint=net["quote_fingerprint"],
                    confirmed=True, local_supply_confirmed=True, payments=[dict(method_id=str(cash.pk),
                    name="Cash", category="cash", amount="94.50", received="94.50")])
        for _ in range(2):
            response = self.client.post(reverse("main:pos_checkout"), sale, content_type="application/json")
            self.assertEqual(response.status_code, 200, response.content)
        snapshot = InvoiceMaster.objects.get(order__organisation=self.org).snapshot
        self.assertEqual(Decimal(snapshot["gst_amount"]), Decimal("4.50"))
        self.assertEqual(Decimal(snapshot["discount"]), Decimal("10"))
        self.assertEqual(Decimal(snapshot["total"]), Decimal("94.50"))
        from .models import POSAction
        sale = POSAction.objects.get(kind="checkout")
        self.assertEqual((sale.discount, sale.coupon, sale.gst, sale.paid),
                         (Decimal("10.00"), "TEN", Decimal("4.50"), Decimal("94.50")))

    def _kitchen_bill(self, **fields):
        from uuid import uuid4
        from .models import MenuItemMaster
        self.org.business_category = "Restaurant & Café"
        self.org.save(update_fields=["business_category"])
        item = MenuItemMaster.objects.get(organisation=self.org)
        return dict(id=str(uuid4()), outlet_id=self.a.pk, status="held", mode="Walk-in",
                    items=[dict(id=item.pk, quantity=1)]) | fields

    def _post_bill(self, payload, endpoint="pos_save_draft", status=200):
        response = self.client.post(reverse(f"main:{endpoint}"), payload, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def _set_paid(self, **features):
        from .models import UserMaster, PlanMaster, SubscriptionMaster
        admin = UserMaster.objects.create_superuser("license-tester")
        plan = PlanMaster.objects.create(name="Counter test", code="test-counter", price=Decimal("299"), **features)
        self.org.subscriptions.update(status="cancelled")
        start = timezone.now() - timedelta(minutes=1)
        sub = SubscriptionMaster(organisation=self.org, plan=plan, status="active",
                                 starts_at=start, ends_at=start + timedelta(days=30))
        sub.save(payment=(plan.price, "TEST-REF-1", admin))
        return sub

    @override_settings(PLATFORM_ADMIN_HOST="testserver", PLATFORM_ADMIN_PROXY_TOKEN="usage-test")
    def test_organisation_limits_match_the_issued_grant_and_daily_usage(self):
        from .models import LicenseUsage, OrganisationMaster, UserMaster
        from .organisation_settings import organisation_limits

        term = self._set_paid(max_outlets=2, daily_users=3, daily_orders=100)
        term.plan.daily_orders = 200
        term.plan.save(update_fields=["daily_orders"])
        day = timezone.localdate()
        other = OrganisationMaster.objects.create(name="Other shop")
        LicenseUsage.objects.create(organisation=other, day=day, orders=99)
        LicenseUsage.objects.create(organisation=self.org, day=day - timedelta(days=1), orders=98)
        LicenseUsage.objects.create(organisation=self.org, day=day, orders=61)
        page = self.client.get(reverse("main:organisation-settings"))
        self.assertContains(page, "Organisation limits")
        self.assertContains(page, "Limit reached")
        expected = [(2, 2, 0), (1, 3, 2), (61, 100, 39)]

        def counts(response):
            return [(m["used"], m["limit"], m["remaining"]) for m in response.context["limits"]]

        self.assertEqual(counts(page), expected)
        with self.assertNumQueries(1):
            organisation_limits(page.wsgi_request.workspace_subscription, 2)
        self.client.force_login(UserMaster.objects.get(username="license-tester"))
        admin_url = reverse("admin:minty_organisation", args=[self.org.pk])
        proxy = {"HTTP_X_VERSABILL_ADMIN_PROXY_TOKEN": "usage-test"}
        home = self.client.get(admin_url, **proxy)
        self.assertContains(home, "39 remaining")
        self.assertEqual(counts(home), expected)
        term.status = "cancelled"
        term.save(update_fields=["status"])
        self.assertNotContains(self.client.get(admin_url, **proxy), "Organisation limits")

    def test_unlimited_plan_usage_excludes_drafts_and_previous_days(self):
        from .models import OrderMaster
        now = timezone.now()
        for status, completed in (("draft", None), ("completed", now), ("completed", now - timedelta(days=1))):
            OrderMaster.objects.create(organisation=self.org, outlet=self.b, created_by=self.owner,
                                       status=status, completed_at=completed)
        response = self.client.get(reverse("main:organisation-settings"))
        self.assertContains(response, "Unlimited")
        self.assertNotContains(response, "<progress")
        self.assertEqual([m["used"] for m in response.context["limits"]], [2, None, 1])

    def test_idle_worker_and_retry_deadlines(self):
        from .management.commands.run_platform_email_worker import Command, next_check
        from .models import PlatformSettingMaster, EmailDelivery
        platform = PlatformSettingMaster.get_settings()
        platform.expiry_reminder_enabled = False
        platform.save()
        with self.assertNumQueries(1):
            Command().process_emails(None)
        now = timezone.localtime().replace(hour=11, minute=59, second=30, microsecond=0)
        self.assertEqual(next_check(None, now), 30)
        EmailDelivery.objects.create(kind="member", source_id=1, available_at=now + timedelta(seconds=12))
        self.assertEqual(next_check(None, now), 12)
        afternoon = now + timedelta(hours=2)
        self.assertEqual(next_check(now, afternoon), 300)

    def test_worker_signal_is_commit_only_and_contains_no_recipient(self):
        from django.db import transaction
        from . import live
        from .models import OrganisationMaster
        with patch.object(live, "URL", "redis://local.invalid"), patch.object(live.bus, "publish") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    OrganisationMaster.objects.create(name="Rollback", pending_welcome_email="abort@example.test")
                    transaction.set_rollback(True)
            publish.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                OrganisationMaster.objects.create(name="Commit", pending_welcome_email="commit@example.test")
                publish.assert_not_called()
            publish.assert_called_once_with(live.MAIL_WAKE)

    def test_worker_redis_failure_uses_timed_recovery(self):
        from .management.commands import run_platform_email_worker as worker
        with patch.object(worker.live, "URL", "redis://local.invalid"), patch.object(
            worker, "wake_client", side_effect=ConnectionError,
        ), patch.object(worker, "sleep") as sleep:
            worker.wait_for_mail(300, Mock())
            sleep.assert_called_once_with(60)

    def test_committed_member_mail_rechecks_invitation_and_is_not_repeated(self):
        from django.core import mail
        from .management.commands.run_platform_email_worker import Command
        from .models import MemberWelcomeEmail, OrganisationMembershipMaster
        member = OrganisationMembershipMaster.objects.get(user__username="2222222222")
        member.user.login_email = member.contact_email = "invite@example.com"
        member.user.save(update_fields=["login_email"])
        member.save(update_fields=["contact_email"])
        MemberWelcomeEmail.objects.create(membership=member, recipient=member.contact_email,
                                          invitation_expires_at=timezone.now() + timedelta(hours=12))
        worker = Command()
        worker.process_emails(timezone.localtime())
        worker.process_emails(timezone.localtime())
        self.assertEqual([message.to for message in mail.outbox], [[member.contact_email]])

    def test_adaptive_polling_and_deadlines(self):
        from .management.commands.run_platform_email_worker import (
            NO_REDIS_BASE_SECONDS,
            NO_REDIS_MAX_IDLE_SECONDS,
            REDIS_MAX_IDLE_SECONDS,
            RESCAN_SECONDS,
            adaptive_idle_seconds,
            next_check,
        )
        from .models import EmailDelivery, SubscriptionMaster

        self.assertEqual(adaptive_idle_seconds(0, has_redis=True), RESCAN_SECONDS)
        self.assertEqual(adaptive_idle_seconds(1, has_redis=True), 300)
        self.assertEqual(adaptive_idle_seconds(2, has_redis=True), 600)
        self.assertEqual(adaptive_idle_seconds(3, has_redis=True), 1200)
        self.assertEqual(adaptive_idle_seconds(10, has_redis=True), REDIS_MAX_IDLE_SECONDS)

        self.assertEqual(adaptive_idle_seconds(0, has_redis=False), NO_REDIS_BASE_SECONDS)
        self.assertEqual(adaptive_idle_seconds(1, has_redis=False), 30)
        self.assertEqual(adaptive_idle_seconds(2, has_redis=False), 60)
        self.assertEqual(adaptive_idle_seconds(3, has_redis=False), 120)
        self.assertEqual(adaptive_idle_seconds(4, has_redis=False), 240)
        self.assertEqual(adaptive_idle_seconds(10, has_redis=False), NO_REDIS_MAX_IDLE_SECONDS)

        now = timezone.localtime().replace(hour=14, minute=0, second=0, microsecond=0)
        EmailDelivery.objects.create(
            kind="organisation", source_id=999, state="sending", available_at=now + timedelta(seconds=45),
        )
        self.assertEqual(next_check(now, now, max_seconds=1800), 45)

        EmailDelivery.objects.all().delete()
        SubscriptionMaster.objects.filter(organisation=self.org).update(ends_at=now + timedelta(seconds=20))
        self.assertEqual(next_check(now, now, max_seconds=1800, check_expired=True), 20)
        self.assertEqual(next_check(now, now, max_seconds=1800, check_expired=False), 1800)

    def test_daily_expiry_reminders_trial_and_paid_with_dedup(self):
        from decimal import Decimal
        from django.core import mail
        from .models import (
            EmailDelivery,
            OrganisationMaster,
            PlanMaster,
            PlatformSettingMaster,
            SubscriptionMaster,
            UserMaster,
        )
        from .management.commands.send_plan_expiry_reminders import send_due_subscription_reminders

        platform = PlatformSettingMaster.get_settings()
        platform.expiry_reminder_enabled = True
        platform.save(update_fields=["expiry_reminder_enabled"])

        admin_user = UserMaster.objects.create_superuser(
            username="reminder-admin", email="admin@example.test", password="pw",
        )
        local_tz = timezone.get_default_timezone()
        base_noon = timezone.localtime(timezone.now(), local_tz).replace(
            hour=12, minute=5, second=0, microsecond=0,
        )
        expiry_at = base_noon + timedelta(days=3, hours=6)

        trial_org = OrganisationMaster.objects.create(
            name="Trial Cafe", email="trial@example.test", is_active=True,
        )
        trial_sub = SubscriptionMaster.objects.create(
            organisation=trial_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=base_noon - timedelta(days=7),
            ends_at=expiry_at,
        )

        paid_org = OrganisationMaster.objects.create(
            name="Paid Bistro", email="paid@example.test", is_active=True,
        )
        plan = PlanMaster.objects.create(
            name="Pro Monthly", price=Decimal("999.00"), billing_days=30, is_active=True,
        )
        SubscriptionMaster(
            organisation=paid_org,
            plan=plan,
            status=SubscriptionMaster.STATUS_ACTIVE,
            starts_at=expiry_at - timedelta(days=30),
            ends_at=expiry_at,
        ).save(payment=(Decimal("999.00"), "PAY-REMIND-1", admin_user))

        expected_phrases = (
            (0, "expires in 3 days"),
            (1, "expires in 2 days"),
            (2, "expires tomorrow"),
            (3, "expires today"),
        )
        for day_offset, phrase in expected_phrases:
            check_now = base_noon + timedelta(days=day_offset)
            mail.outbox.clear()
            stats = send_due_subscription_reminders(platform, now=check_now)
            self.assertEqual(stats["sent"], 2)
            self.assertEqual(len(mail.outbox), 2)
            by_to = {msg.to[0]: msg for msg in mail.outbox}
            self.assertIn(phrase, by_to["trial@example.test"].subject)
            self.assertIn("Minty trial", by_to["trial@example.test"].subject)
            self.assertIn(phrase, by_to["paid@example.test"].subject)
            self.assertIn("Pro Monthly", by_to["paid@example.test"].subject)

            # Repeating on the same day must never duplicate emails.
            repeat = send_due_subscription_reminders(platform, now=check_now + timedelta(minutes=10))
            self.assertEqual(repeat["sent"], 0)
            self.assertEqual(len(mail.outbox), 2)

        # Verify legacy day-3 marker suppresses day 3 without skipping days 2..0.
        EmailDelivery.objects.filter(kind="expiry").delete()
        SubscriptionMaster.objects.filter(organisation=paid_org).update(expiry_reminder_for=None)
        SubscriptionMaster.objects.filter(pk=trial_sub.pk).update(expiry_reminder_for=expiry_at)
        mail.outbox.clear()
        legacy_stats = send_due_subscription_reminders(platform, now=base_noon)
        self.assertEqual(legacy_stats["sent"], 1)
        self.assertEqual([m.to[0] for m in mail.outbox], ["paid@example.test"])

        day2_stats = send_due_subscription_reminders(platform, now=base_noon + timedelta(days=1))
        self.assertEqual(day2_stats["sent"], 2)

    def test_worker_skips_repeat_reminder_scan_same_day(self):
        from .management.commands.run_platform_email_worker import Command
        from .models import PlatformSettingMaster

        platform = PlatformSettingMaster.get_settings()
        platform.expiry_reminder_enabled = True
        platform.subscription_expired_email_enabled = False
        platform.save(update_fields=["expiry_reminder_enabled", "subscription_expired_email_enabled"])

        worker = Command()
        local_afternoon = timezone.localtime().replace(hour=13, minute=0, second=0, microsecond=0)
        with patch("main.management.commands.run_platform_email_worker.timezone.now", return_value=local_afternoon):
            last_reminder = worker.process_emails(None)
            self.assertIsNotNone(last_reminder)
            with self.assertNumQueries(1):
                worker.process_emails(last_reminder)

    def test_subscription_expired_email_rules_and_dedup(self):
        from decimal import Decimal
        from django.core import mail
        from .management.commands.run_platform_email_worker import Command
        from .models import OrganisationMaster, PlanMaster, PlatformSettingMaster, SubscriptionMaster, UserMaster

        platform = PlatformSettingMaster.get_settings()
        platform.expiry_reminder_enabled = False
        platform.subscription_expired_email_enabled = True
        platform.save(update_fields=["expiry_reminder_enabled", "subscription_expired_email_enabled"])

        now = timezone.now()
        admin_user = UserMaster.objects.create_superuser(
            username="expired-admin", email="expadmin@example.test", password="pw",
        )
        plan = PlanMaster.objects.create(
            name="Starter Plan", price=Decimal("499.00"), billing_days=30, is_active=True,
        )

        # 1. Expired free trial -> should send once
        trial_org = OrganisationMaster.objects.create(name="Expired Trial", email="exptrial@example.test")
        SubscriptionMaster.objects.create(
            organisation=trial_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=now - timedelta(days=11),
            ends_at=now - timedelta(hours=2),
        )

        # 2. Expired paid plan -> should send once
        paid_org = OrganisationMaster.objects.create(name="Expired Paid", email="exppaid@example.test")
        SubscriptionMaster(
            organisation=paid_org,
            plan=plan,
            status=SubscriptionMaster.STATUS_ACTIVE,
            starts_at=now - timedelta(days=31),
            ends_at=now - timedelta(days=1),
        ).save(payment=(Decimal("499.00"), "PAY-EXP-1", admin_user))

        # 3. Expired then renewed -> must NOT send expired email
        renewed_org = OrganisationMaster.objects.create(name="Renewed Org", email="renewed@example.test")
        SubscriptionMaster.objects.create(
            organisation=renewed_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=now - timedelta(days=11),
            ends_at=now - timedelta(hours=3),
        )
        renew_start = now - timedelta(hours=2)
        SubscriptionMaster(
            organisation=renewed_org,
            plan=plan,
            status=SubscriptionMaster.STATUS_ACTIVE,
            starts_at=renew_start,
            ends_at=renew_start + timedelta(days=30),
        ).save(payment=(Decimal("499.00"), "PAY-EXP-2", admin_user))

        # 4. Cancelled -> must NOT send
        cancelled_org = OrganisationMaster.objects.create(name="Cancelled Org", email="cancel@example.test")
        cancelled = SubscriptionMaster.objects.create(
            organisation=cancelled_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=now - timedelta(days=11),
            ends_at=now - timedelta(hours=4),
        )
        SubscriptionMaster.objects.filter(pk=cancelled.pk).update(status=SubscriptionMaster.STATUS_CANCELLED)

        # 5. Archived org -> must NOT send
        archived_org = OrganisationMaster.objects.create(
            name="Archived Org", email="archived@example.test", is_active=False,
        )
        SubscriptionMaster.objects.create(
            organisation=archived_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=now - timedelta(days=11),
            ends_at=now - timedelta(hours=4),
        )

        # 6. Old expiry outside 7-day lookback -> must NOT send
        old_org = OrganisationMaster.objects.create(name="Old Expired", email="old@example.test")
        SubscriptionMaster.objects.create(
            organisation=old_org,
            status=SubscriptionMaster.STATUS_TRIAL,
            starts_at=now - timedelta(days=30),
            ends_at=now - timedelta(days=15),
        )

        worker = Command()
        mail.outbox.clear()
        worker.process_emails(None)
        expired_msgs = {msg.to[0]: msg for msg in mail.outbox if "expired" in msg.subject.lower()}
        self.assertEqual(set(expired_msgs), {"exptrial@example.test", "exppaid@example.test"})
        self.assertIn("Minty trial", expired_msgs["exptrial@example.test"].subject)
        self.assertIn("Starter Plan", expired_msgs["exppaid@example.test"].subject)
        self.assertIn(paid_org.organisation_id, expired_msgs["exppaid@example.test"].body)

        # Repeating worker cycle must not send duplicates or do extra queries.
        before_count = len(mail.outbox)
        with self.assertNumQueries(1):
            worker.process_emails(None)
        self.assertEqual(len(mail.outbox), before_count)

    def test_otp_delivery_stays_synchronous(self):
        from django.core import mail
        from django.test import Client
        from .models import EmailDelivery

        mail.outbox.clear()
        anon = Client()
        response = anon.post(
            reverse("main:request_otp"),
            data='{"mode":"admin","email":"otp-fast@example.test","consent":true}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m.to for m in mail.outbox], [["otp-fast@example.test"]])
        self.assertFalse(EmailDelivery.objects.exists())

    def test_pos_configuration_inheritance_and_cross_tenant_scope(self):
        from django.core.exceptions import ValidationError
        from .models import OrganisationMaster, OrganisationPOSSettingsMaster, OutletPOSSettingsMaster
        from .services.pricing import billing_config
        with self.assertNumQueries(1):
            self.assertEqual(billing_config(self.org, self.a), ('INR', ['walk_in', 'dine_in', 'takeaway'], False, False))
        local = OutletPOSSettingsMaster.objects.create(outlet=self.a, enable_delivery=True, enable_takeaway=False)
        self.assertEqual(billing_config(self.org, self.a)[1], ['walk_in', 'dine_in'])
        OrganisationPOSSettingsMaster.objects.create(organisation=self.org, enable_delivery=True)
        self.assertEqual(billing_config(self.org, self.a)[1], ['walk_in', 'delivery'])
        local.enable_delivery = False
        local.save()
        self.assertEqual(billing_config(self.org, self.a)[1], ['walk_in'])
        with self.assertRaises(ValidationError):
            billing_config(OrganisationMaster.objects.create(name="Elsewhere"), self.a)

    def test_dashboard_compared_windows_keep_exact_boundaries(self):
        from .dashboard_reporting import dashboard_totals, midnight, TZ
        from .models import OrderMaster
        today = midnight(timezone.localdate(timezone=TZ))
        elapsed = timedelta(hours=5)
        for offset, amount in [(0, "10.15"), (5, "900"), (-24, "5"), (-19, "7"), (-168, "2"), (-163, "3")]:
            OrderMaster.objects.create(organisation=self.org, outlet=self.a, created_by=self.owner,
                                       status="completed", completed_at=today + timedelta(hours=offset), total=amount)
        with self.assertNumQueries(1):
            totals = dashboard_totals(OrderMaster.objects.filter(organisation=self.org), today,
                today - timedelta(days=1), elapsed, today - timedelta(days=6), today + elapsed, 7, self.org)
        self.assertEqual(totals['sales'], Decimal('10.15'))
        self.assertEqual(totals['old_sales'], Decimal('5'))
        self.assertEqual(totals['range_sales'], Decimal('22.15'))
        self.assertEqual(totals['previous_sales'], Decimal('2'))
        self.assertEqual(totals['walkins'], 3)

    def test_catalogue_first_page_preserves_exact_count_and_cache_policy(self):
        from .models import MenuItemMaster, MenuItemOutletPriceMaster
        item = MenuItemMaster.objects.get(organisation=self.org)
        item.barcode = "CODE123"
        item.save(update_fields=["barcode"])
        MenuItemOutletPriceMaster.objects.create(outlet=self.a, item=item, selling_price=Decimal("19.35"))
        url = reverse("main:pos_products")
        params = {"outlet_id": self.a.pk}
        response = self.client.get(url, params)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json()["count"], 1)
        card = response.json()["items"][0]
        self.assertEqual(Decimal(card["price"]), Decimal("19.35"))
        self.assertEqual(Decimal(card["stock"]), Decimal("3"))
        self.assertEqual(card["category_name"], "Food")
        for query in ({"q": "CODE123", "scan": "1"}, {"q": "Tracked"}):
            self.assertEqual(self.client.get(url, {**params, **query}).json()["items"], [card])
        MenuItemMaster.objects.bulk_create([
            MenuItemMaster(organisation=self.org, category=item.category, name=f"Item {i}", selling_price=1)
            for i in range(49)
        ])
        first = self.client.get(url, params).json()
        self.assertEqual((len(first["items"]), first["count"], first["has_next"]), (48, 50, True))
        second = self.client.get(url, {**params, "page": "2"}).json()
        self.assertEqual((len(second["items"]), second["count"], second["has_next"]), (2, 50, False))

    async def test_asgi_stream_reads_bounded_batches(self):
        from django.http import StreamingHttpResponse
        from .csv_exports import AsyncStreamingMiddleware
        consumed = []
        def rows():
            for i in range(10):
                consumed.append(i)
                yield b"x" * 16384
        response = AsyncStreamingMiddleware(lambda request: StreamingHttpResponse(rows()))(SimpleNamespace(scope={}))
        self.assertTrue(response.is_async)
        stream = aiter(response.streaming_content)
        self.assertEqual(len(await anext(stream)), 65536)
        self.assertEqual(len(consumed), 4)
        self.assertEqual(sum([len(chunk) async for chunk in stream]), 6 * 16384)

    def test_live_kot_after_commit_only(self):
        from django.db import transaction
        from . import live
        from .models import KitchenTicketMaster, OrderMaster
        order = OrderMaster.objects.create(organisation=self.org, outlet=self.a, created_by=self.owner)
        with patch.object(live.bus, "publish") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    KitchenTicketMaster.objects.create(order=order, number=1)
                    transaction.set_rollback(True)
            publish.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                ticket = KitchenTicketMaster.objects.create(order=order, number=1)
                publish.assert_not_called()
            publish.assert_called_once_with(f"kot:{self.org.pk}:{self.a.pk}")
            publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                ticket.status = "ready"
                ticket.save(update_fields=["status"])
            publish.assert_called_once_with(f"stage:{self.org.pk}:{self.a.pk}")

    def test_live_inbox_routing_and_stock_threshold(self):
        from . import live
        from .inventory_management import set_reorder_level
        from .models import NotificationMaster, MenuItemMaster
        item = MenuItemMaster.objects.get(organisation=self.org)
        with patch.object(live.bus, "publish") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                set_reorder_level(item=item, outlet=self.a, reorder_level="2")
            publish.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                set_reorder_level(item=item, outlet=self.a, reorder_level="3")
            publish.assert_called_once_with(f"stock:{self.org.pk}:{self.a.pk}")
            publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                notice = NotificationMaster.objects.create(organisation=self.org, recipient=self.owner, title="Private")
            publish.assert_called_once_with(f"notice:{self.org.pk}:{self.owner.pk}")
            publish.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                notice.delete()
            publish.assert_called_once_with(f"notice:{self.org.pk}:{self.owner.pk}")

    def test_live_ticket_binds_session_outlet_and_permissions(self):
        from django.core import signing
        from . import live
        term = self.org.subscriptions.get()
        request = SimpleNamespace(scope={"minty_start": 1}, session=self.client.session, path_info="/main/kitchen/")
        # workspace_required has already opened the session to verify membership.
        self.assertEqual(request.session["active_membership_id"], self.membership.pk)
        salt = "minty.live." + request.session.session_key
        with self.assertNumQueries(0):
            token = live.ticket(request, self.membership, self.a, True, False, term)
        topics, _ = signing.loads(token, salt=salt)
        self.assertIn(f"kot:{self.org.pk}:{self.a.pk}", topics)
        self.assertNotIn(f"kot:{self.org.pk}:{self.b.pk}", topics)
        self.assertNotIn(f"stock:{self.org.pk}:{self.a.pk}", topics)
        with self.assertRaises(signing.BadSignature):
            signing.loads(token, salt=salt + "other")
        locked = live.ticket(request, self.membership, self.a, False, False, term)
        topics, _ = signing.loads(locked, salt=salt)
        self.assertFalse(any(key.startswith(("stage:", "kot:", "stock:")) for key in topics))

    def test_stream_rejects_forged_or_cross_site_requests_without_database_access(self):
        from asgiref.sync import async_to_sync
        from unittest.mock import AsyncMock
        from . import live
        scope = {"type": "http", "path": live.PATH, "method": "GET", "query_string": b"", "scheme": "https"}
        for origin in [b"same-origin", b"cross-site"]:
            scope["headers"] = [(b"host", b"testserver"), (b"cookie", b"sessionid=wrong"),
                                (b"sec-fetch-site", origin), (b"x-minty-live", b"forged")]
            send = AsyncMock()
            with self.assertNumQueries(0), patch.object(live.bus, "versions") as versions:
                async_to_sync(live.events)(scope, AsyncMock(), send)
            versions.assert_not_called()
            self.assertEqual(send.await_args_list[0].args[0]["status"], 403)

    def test_notifications_are_private_and_reads_are_per_membership(self):
        from django.test import Client
        from .models import NotificationMaster, OrganisationMaster, UserMaster

        url = reverse("main:notification_feed") + f"?open=1&member={self.membership.pk}"
        other = OrganisationMaster.objects.create(name="Other")
        staff = UserMaster.objects.get(username="2222222222")
        NotificationMaster.objects.create(organisation=other, title="Outside")
        NotificationMaster.objects.create(organisation=self.org, recipient=staff, title="Private")
        notice = NotificationMaster.objects.create(organisation=self.org, title="<script>unsafe</script>",
                                                    link="javascript:alert(1)")
        result = self.client.get(url).json()
        self.assertTrue(result["unread"])
        self.assertNotIn("Private", result["html"])
        self.assertNotIn("Outside", result["html"])
        self.assertNotIn("javascript:", result["html"])
        self.assertIn("&lt;script&gt;", result["html"])
        self.assertEqual(self.client.post(url, {"cursor": "bad"}).status_code, 400)
        secure = Client(enforce_csrf_checks=True)
        secure.cookies = self.client.cookies.copy()
        self.assertEqual(secure.post(url, {"cursor": result["cursor"]}).status_code, 403)
        self.assertEqual(self.client.post(url, {"cursor": result["cursor"]}).status_code, 200)
        self.assertFalse(self.client.get(url).json()["unread"])
        notice.refresh_from_db()
        self.assertIsNone(notice.read_at)
        NotificationMaster.objects.create(organisation=self.org, title="Later")
        self.assertTrue(self.client.get(url).json()["unread"])
        self.client.force_login(staff)
        session = self.client.session
        pk = self.org.memberships.get(user=staff).pk
        session["active_membership_id"] = pk
        session["active_outlet_id"] = self.a.pk
        session.save()
        self.assertEqual(self.client.get(url).status_code, 409)
        other_url = reverse("main:notification_feed") + f"?open=1&member={pk}"
        self.assertIn("Private", self.client.get(other_url).json()["html"])
        self.assertEqual(self.client.post(other_url, {"cursor": result["cursor"]}).status_code, 400)

    def test_notifications_respect_outlet_plan_and_daily_seats(self):
        from .models import InventoryStockBalanceMaster, KitchenTicketMaster, OrderMaster, LicenseUsage
        url = reverse("main:notification_feed") + f"?open=1&member={self.membership.pk}"
        for outlet, number in [(self.a, 101), (self.b, 102)]:
            order = OrderMaster.objects.create(organisation=self.org, outlet=outlet, created_by=self.owner)
            KitchenTicketMaster.objects.create(order=order, number=number)
        InventoryStockBalanceMaster.objects.filter(outlet=self.b).update(quantity_on_hand=0)
        html = self.client.get(url).json()["html"]
        self.assertIn("KOT 101", html)
        self.assertNotIn("KOT 102", html)
        self.assertNotIn("Low stock", html)
        InventoryStockBalanceMaster.objects.filter(outlet=self.a).update(quantity_on_hand=0)
        self.assertIn("Low stock", self.client.get(url).json()["html"])
        self._set_paid(kitchen=False, inventory=False, daily_users=2)
        self.assertEqual(self.client.get(url).status_code, 402)
        self.assertFalse(LicenseUsage.objects.exists())
        self.assertEqual(self.client.get(reverse("main:users")).status_code, 200)
        html = self.client.get(url).json()["html"]
        self.assertNotIn("KOT", html)
        self.assertNotIn("Low stock", html)

    def test_existing_member_and_repeat_invitation(self):
        from .models import MemberWelcomeEmail, UserMaster
        member = UserMaster.objects.get(username="2222222222")
        member.login_email = "team@example.com"
        member.save(update_fields=["login_email"])
        url = reverse("main:create_staff")
        body = dict(full_name="Staff", email=" Team@Example.com ", role_id=self.org.roles.get(code="staff").pk,
                    outlet_ids=[self.a.pk])
        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 403)
        session = self.client.session
        session["otp_verified_at"] = timezone.now().timestamp()
        session.save()
        response = self.client.post(url, body, content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["field"], "email")
        self.assertRedirects(self.client.post(url, body), reverse("main:users"))
        self.assertFalse(MemberWelcomeEmail.objects.exists())
        body["email"] = "invited@example.com"
        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 201)
        self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 409)
        self.assertEqual(MemberWelcomeEmail.objects.count(), 1)

    def test_paid_confirmation_uses_issued_terms_once(self):
        from django.core import mail
        from .management.commands.run_platform_email_worker import Command
        from .models import EmailDelivery, PlatformSettingMaster
        self.org.email = "accounts@example.com"
        self.org.save(update_fields=["email"])
        term = self._set_paid(daily_users=3, daily_orders=99)
        term.plan.name = "Changed later"
        term.plan.save()
        settings = PlatformSettingMaster.get_settings()
        settings.activation_email_subject = "Confirmed ${plan_name}"
        worker = Command()
        self.assertEqual(len(mail.outbox), 0)
        worker.send_activations(settings)
        worker.send_activations(settings)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [self.org.email])
        self.assertEqual(email.subject, "Confirmed Counter test")
        self.assertIn("Daily orders: 99", email.body)
        self.assertIn("Your plan details", email.alternatives[0].content)
        self.assertNotIn("TEST-REF", email.body)
        self.assertEqual(EmailDelivery.objects.get(kind="plan_activation").state, "accepted")

    def test_disabled_activation_template_skips_new_jobs(self):
        from .models import EmailDelivery, PlatformSettingMaster
        platform = PlatformSettingMaster.get_settings()
        platform.activation_email_enabled = False
        platform.save()
        self._set_paid()
        self.assertFalse(EmailDelivery.objects.filter(kind="plan_activation").exists())

    def test_missing_organisation_address_does_not_send_to_another_account(self):
        from django.core import mail
        from .management.commands.run_platform_email_worker import Command
        from .models import EmailDelivery, PlatformSettingMaster
        self._set_paid()
        Command().send_activations(PlatformSettingMaster.get_settings())
        self.assertFalse(mail.outbox)
        self.assertEqual(EmailDelivery.objects.get(kind="plan_activation").last_error, "MissingOrganisationEmail")

    def test_cancelled_activation_does_not_send(self):
        from django.core import mail
        from .management.commands.run_platform_email_worker import Command
        from .models import PlatformSettingMaster
        self.org.email = "cancel@example.com"
        self.org.save(update_fields=["email"])
        term = self._set_paid()
        term.status = "cancelled"
        term.save(update_fields=["status"])
        Command().send_activations(PlatformSettingMaster.get_settings())
        self.assertFalse(mail.outbox)

    def test_plan_controls_and_direct_requests(self):
        from .models import OrderMaster
        sub = self._set_paid(tables=False, kitchen=False, roles=False, reports=False, inventory=False)
        bill = self._kitchen_bill()
        page = self.client.get(reverse("main:pos"))
        self.assertContains(page, 'id="planUpgrade"')
        self.assertContains(page, 'data-plan-lock="kitchen"')
        self.assertContains(page, 'data-plan-lock="tables"')
        self.assertContains(page, 'data-plan-lock="inventory"')
        for view in ("kitchen", "tables", "restaurant_table_picker", "inventory", "permissions", "reports"):
            with self.subTest(view=view):
                response = self.client.get(reverse(f"main:{view}"), HTTP_ACCEPT="application/json")
                self.assertEqual(response.status_code, 402)
                self.assertIn("plan_lock", response.json())
        self.assertEqual(self._post_bill(dict(bill, send_kot=True), status=402)["plan_lock"], "kitchen")
        self._post_bill(dict(bill, mode="Dine in"), "pos_quote", 402)
        self._post_bill(dict(bill, mode="dine_in"), status=402)
        self._post_bill(dict(bill, mode=" Dine in "), "pos_checkout", 402)
        self.assertFalse(OrderMaster.objects.exists())
        sub.plan.kitchen = True
        sub.plan.save()
        self.assertEqual(self.client.get(reverse("main:kitchen")).status_code, 402)
        sub.status = "cancelled"
        sub.save(update_fields=["status"])
        self.assertEqual(self.client.get(reverse("main:pos")).status_code, 402)

    def test_license_required_even_with_a_warm_session(self):
        from .models import LicenseMaster
        term = self._set_paid(daily_users=2)
        url = reverse("main:pos")
        self.assertEqual(self.client.get(url).status_code, 200)
        with patch("main.access_control.timezone", wraps=timezone) as clock:
            clock.now.return_value = term.ends_at
            with patch("main.models.timezone", clock):
                self.assertFalse(term.license.is_valid)
            self.assertEqual(self.client.get(url).status_code, 402)
        LicenseMaster.objects.filter(subscription=term).delete()
        self.assertEqual(self.client.get(url).status_code, 402)

    def test_daily_order_gate_rolls_back_and_allows_replay(self):
        from .models import (OrganisationPaymentTypeMaster, KitchenTicketMaster, InvoiceMaster,
                             OrderMaster, InventoryStockBalanceMaster, LicenseUsage)
        from uuid import uuid4
        from django.db import IntegrityError
        self._set_paid(kitchen=False, daily_orders=1, daily_users=2)
        cash = OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="Cash", category="cash")
        bill = self._kitchen_bill(mode="Takeaway")
        quote = self._post_bill(bill, "pos_quote")
        sale = dict(bill, quote_fingerprint=quote["quote_fingerprint"], confirmed=True, payments=[
            dict(method_id=str(cash.pk), name="Cash", category="cash", amount=quote["total"], received=quote["total"])])
        with patch("main.pos_checkout.issue_invoice", side_effect=IntegrityError()):
            self._post_bill(sale, "pos_checkout", 409)
        self.assertEqual(LicenseUsage.objects.get().orders, 0)
        for replay in (False, True):
            self.assertEqual(self._post_bill(sale, "pos_checkout")["replayed"], replay)
        self._post_bill(bill, "pos_quote", 402)
        self._post_bill(dict(sale, id=str(uuid4())), "pos_checkout", 402)
        self.assertEqual(LicenseUsage.objects.get().orders, 1)
        self.assertEqual(OrderMaster.objects.count(), 1)
        self.assertEqual(InvoiceMaster.objects.count(), 1)
        self.assertEqual(InventoryStockBalanceMaster.objects.get(outlet=self.a).quantity_on_hand, 2)
        self.assertFalse(KitchenTicketMaster.objects.exists())

    def test_distinct_users_reset_and_outlet_cap(self):
        from .models import LicenseUsage, OrganisationMembershipMaster
        self._set_paid(max_outlets=2, daily_users=1)
        for _ in range(2):
            self.assertEqual(self.client.get(reverse("main:pos")).status_code, 200)
        self.assertEqual(LicenseUsage.objects.get().users, [self.owner.pk])
        self.assertEqual(self.client.post(reverse("main:store-settings"), {
            "action": "add_outlet", "name": "Third",
        }).status_code, 402)
        self.assertEqual(self.org.outlets.count(), 2)
        member = OrganisationMembershipMaster.objects.get(user__username="2222222222")
        self.client.force_login(member.user)
        session = self.client.session
        session.update({"active_membership_id": member.pk, "active_outlet_id": self.a.pk})
        session.save()
        from .models import PermissionMaster
        member.role.permissions.add(PermissionMaster.objects.create(code="pos.use", name="POS", module="POS"))
        url = reverse("main:pos")
        response = self.client.get(url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()["plan_lock"], "daily_users")
        tomorrow = timezone.localdate() + timedelta(days=1)
        with patch("main.access_control.timezone.localdate", return_value=tomorrow):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(LicenseUsage.objects.get(day=tomorrow).users, [member.user_id])

    def test_pos_journal_no_op_cancel_and_rollback(self):
        from django.db import IntegrityError
        from .models import POSAction, OrderMaster

        bill = self._kitchen_bill(status="draft")
        with patch("main.pos_activity.POSAction.objects.bulk_create", side_effect=IntegrityError("journal")):
            self._post_bill(bill, status=409)
        self.assertFalse(OrderMaster.objects.exists())
        bill["version"] = self._post_bill(bill)["version"]
        self._post_bill(bill)
        self.assertEqual(POSAction.objects.count(), 1)
        bill["items"][0]["quantity"] = 2
        bill["version"] = self._post_bill(bill)["version"]
        self._post_bill(bill, "pos_cancel_draft")
        self._post_bill(bill, "pos_cancel_draft", status=409)
        events = list(POSAction.objects.order_by("pk"))
        self.assertEqual([e.kind for e in events], ["created", "updated", "cancelled"])
        self.assertEqual(Decimal(events[0].items[0]["quantity"]), 1)
        self.assertEqual(Decimal(events[1].items[0]["quantity"]), 2)
        self.assertEqual(events[2].actor_id, self.owner.pk)

    def test_pos_journal_split_payment_and_dispatch(self):
        from .models import OrganisationPaymentTypeMaster, InvoiceMaster, POSAction
        from .pos_invoices import authorize_receipt_dispatch, report_receipt_dispatch

        cash = OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="Cash", category="cash")
        bill = self._kitchen_bill()
        quote = self._post_bill(bill, "pos_quote")
        payment = dict(method_id=str(cash.pk), name="Cash", category="cash", amount="0.50", received="0.50")
        sale = dict(bill, quote_fingerprint=quote["quote_fingerprint"], confirmed=True,
                    payments=[payment, {**payment, "received": "1.00"}])
        for _ in range(2):
            self._post_bill(sale, "pos_checkout")
        history = POSAction.objects.order_by("occurred_at", "pk")
        self.assertEqual(history.first().kind, "created")
        self.assertEqual(history.last().kind, "checkout")
        self.assertEqual(POSAction.objects.get(kind="checkout").paid, Decimal("1.00"))
        self.assertEqual(POSAction.objects.filter(kind="payment").count(), 2)
        self.assertEqual(POSAction.objects.filter(kind="invoice").count(), 1)
        invoice = InvoiceMaster.objects.get()
        settings = {"allow_reprint": False}
        _, _, dispatch = authorize_receipt_dispatch(invoice, self.owner, settings)
        self.assertIsNone(authorize_receipt_dispatch(invoice, self.owner, settings)[2])
        request = SimpleNamespace(user=self.owner, POST={"state": "dispatched", "dispatch": str(dispatch.token)})
        for _ in range(2):
            report_receipt_dispatch(request, invoice)
        self.assertEqual(POSAction.objects.filter(kind="print").count(), 1)
        self.assertEqual(POSAction.objects.filter(kind="dispatched").count(), 1)

    def test_kitchen_hold_send_recover_and_additions(self):
        from .models import (DiningTableMaster, KitchenTicketMaster, InvoiceMaster,
                             OrderPaymentMaster, InventoryStockBalanceMaster, OrderMaster)
        table = DiningTableMaster.objects.create(outlet=self.a, name="Table 4")
        bill = self._kitchen_bill(mode="Dine in", table_id=table.pk, note="No sugar")
        for status in ("draft", "held"):
            result = self._post_bill(dict(bill, status=status))
            self.assertIsNone(result["kot_id"])
            bill["version"] = result["version"]
        sent = self._post_bill(dict(bill, send_kot=True))
        self.assertNotIn("kot_url", sent)
        self._post_bill(dict(bill, send_kot=True), status=409)
        bill["version"] = sent["version"]
        self.assertIsNone(self._post_bill(dict(bill, send_kot=True))["kot_id"])
        ticket = KitchenTicketMaster.objects.get()
        self.assertEqual((ticket.number, ticket.note, ticket.status), (1, "No sugar", "new"))
        self.assertEqual(ticket.order.status, OrderMaster.Status.HELD)
        params = dict(id=bill["id"], outlet_id=self.a.pk)
        saved = self.client.get(reverse("main:pos_drafts"), params).json()["orders"][0]
        self.assertTrue(saved["sent_to_kitchen"])
        self.assertEqual(saved["table"], table.name)
        recovered = self.client.get(reverse("main:pos_recover"), params).json()["order"]
        self.assertEqual(Decimal(recovered["items"][0]["sent"]), 1)
        self._post_bill(bill, "pos_cancel_draft", 400)
        self._post_bill(dict(bill, table_id=None), status=400)
        bill["items"][0]["quantity"] = 3
        self._post_bill(dict(bill, send_kot=True))
        self.assertEqual(ticket.order.kitchen_tickets.get(number=2).items.get().quantity, 2)
        ticket.order.refresh_from_db()
        bill["version"] = ticket.order.updated_at.isoformat()
        bill["items"][0]["quantity"] = 2
        self._post_bill(bill, status=400)
        self._post_bill(self._kitchen_bill(send_kot=True), status=400)
        self.assertEqual(InventoryStockBalanceMaster.objects.get(outlet=self.a).quantity_on_hand, 3)
        self.assertFalse(OrderPaymentMaster.objects.exists())
        self.assertFalse(InvoiceMaster.objects.exists())

    def test_kitchen_checkout_modes_and_replay(self):
        from .models import (OrganisationPaymentTypeMaster, KitchenTicketMaster, InvoiceMaster,
                             OrderPaymentMaster, InventoryStockBalanceMaster)
        cash = OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="Cash", category="cash")
        for mode, manual, count in (("Walk-in", False, 0), ("Walk-in", True, 1), ("Takeaway", False, 2)):
            bill = self._kitchen_bill(mode=mode)
            if manual:
                result = self._post_bill(dict(bill, send_kot=True))
                bill["version"] = result["version"]
                self.assertIsNotNone(result["kot_id"])
            quote = self._post_bill(bill, "pos_quote")
            sale = dict(bill, quote_fingerprint=quote["quote_fingerprint"], confirmed=True,
                        local_supply_confirmed=True, payments=[dict(method_id=str(cash.pk), name="Cash",
                        category="cash", amount=quote["total"], received=quote["total"])])
            for retry in (False, True):
                self.assertEqual(self._post_bill(sale, "pos_checkout")["replayed"], retry)
                self.assertEqual(KitchenTicketMaster.objects.count(), count)
        self.assertEqual(InvoiceMaster.objects.count(), 3)
        self.assertEqual(OrderPaymentMaster.objects.count(), 3)
        self.assertEqual(InventoryStockBalanceMaster.objects.get(outlet=self.a).quantity_on_hand, 0)

    def test_kitchen_checkout_sends_only_remaining_items(self):
        from .models import (KitchenTicketItemMaster, OrganisationPrintSettingsMaster, OrganisationPOSSettingsMaster,
                             OrganisationPaymentTypeMaster, OrderMaster)
        cash = OrganisationPaymentTypeMaster.objects.create(organisation=self.org, name="Cash", category="cash")
        OrganisationPrintSettingsMaster.objects.create(organisation=self.org, auto_print_kot=True)
        bill = self._kitchen_bill(mode="Delivery", address="Test address")
        self._post_bill(dict(bill, send_kot=True), status=400)
        OrganisationPOSSettingsMaster.objects.create(organisation=self.org, enable_delivery=True)
        sent = self._post_bill(dict(bill, send_kot=True))
        self.assertContains(self.client.get(sent["kot_url"]), "Kitchen order ticket")
        bill["version"] = sent["version"]
        bill["items"][0]["quantity"] = 3
        quote = self._post_bill(bill, "pos_quote")
        sale = dict(bill, quote_fingerprint=quote["quote_fingerprint"], confirmed=True, payments=[
            dict(method_id=str(cash.pk), name="Cash", category="cash", amount=quote["total"], received=quote["total"])])
        result = self._post_bill(sale, "pos_checkout")
        self.assertNotEqual(result["kot_url"], sent["kot_url"])
        self.assertNotIn("kot_url", self._post_bill(sale, "pos_checkout"))
        self.assertEqual(OrderMaster.objects.get().status, "completed")
        self.assertEqual(list(KitchenTicketItemMaster.objects.order_by("ticket__number")
                              .values_list("quantity", flat=True)), [1, 2])

    def test_kitchen_ticket_failure_rolls_back(self):
        from django.db import IntegrityError
        from .models import KitchenTicketMaster, OrderMaster
        bill = self._kitchen_bill(send_kot=True)
        with patch("main.services.restaurant.KitchenTicketItemMaster.objects.bulk_create",
                   side_effect=IntegrityError("Simulated write failure")):
            self._post_bill(bill, status=409)
        self.assertFalse(OrderMaster.objects.exists())
        self.assertFalse(KitchenTicketMaster.objects.exists())
        self.assertIsNotNone(self._post_bill(bill)["kot_id"])

    def test_kitchen_refresh_detects_replacement_outside_current_stage(self):
        from .models import KitchenTicketMaster

        url = reverse("main:kitchen")
        params = dict(fragment="queue", stage="preparing", outlet=self.a.pk)
        first = self._post_bill(self._kitchen_bill(send_kot=True))["kot_id"]
        response = self.client.get(url, params)
        self.assertContains(response, f'data-latest-ticket="{first}"')
        etag = response["ETag"]
        self.assertEqual(self.client.get(url, params, HTTP_IF_NONE_MATCH=etag).status_code, 304)
        self.assertEqual(self.client.get(url, dict(params, outlet=self.b.pk)).status_code, 409)
        # Same counts and same (empty) Preparing page, but a different KOT in New.
        KitchenTicketMaster.objects.filter(pk=first).update(status="served")
        second = self._post_bill(self._kitchen_bill(send_kot=True))["kot_id"]
        changed = self.client.get(url, dict(params, after=first), HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(changed["X-Kitchen-Arrivals"], "1")
        self.assertContains(changed, f'data-latest-ticket="{second}"')
        self.assertNotEqual(changed["ETag"], etag)
        self._post_bill(self._kitchen_bill(send_kot=True))
        batch = self.client.get(url, dict(params, stage="new", after=first))
        self.assertEqual(batch["X-Kitchen-Arrivals"], "2")
        self.assertContains(batch, f'data-ticket-id="{second}"')

    def test_kitchen_scope_permissions_and_stale_update(self):
        from .models import OrganisationMembershipMaster, PermissionMaster, KitchenTicketMaster
        bill = self._kitchen_bill(send_kot=True)
        self._post_bill(dict(bill, outlet_id=self.b.pk), status=409)
        self._post_bill(dict(bill, send_kot="true"), status=400)
        self.org.business_category = "Retail"
        self.org.save(update_fields=["business_category"])
        # A full-access trial allows an explicit kitchen send regardless of category.
        self.assertContains(self.client.get(reverse("main:pos")), 'id="sendKitchen"')
        sent = self._post_bill(bill)
        member = OrganisationMembershipMaster.objects.get(user__username="2222222222")
        self.client.force_login(member.user)
        session = self.client.session
        session.update({"active_membership_id": member.pk, "active_outlet_id": self.a.pk})
        session.save()
        kitchen = reverse("main:kitchen")
        self.assertEqual(self.client.get(kitchen).status_code, 403)
        def grant(code):
            member.role.permissions.add(PermissionMaster.objects.create(code=code, name=code, module="Test"))
        grant("kitchen.view")
        self.assertContains(self.client.get(kitchen), "View only")
        self.assertEqual(self.client.get(reverse("main:orders")).status_code, 403)
        self._post_bill(bill, status=403)
        advance = reverse("main:restaurant_advance", args=[sent["kot_id"]])
        def move(stage):
            return self.client.post(advance, dict(outlet_id=self.a.pk, expected=stage),
                                    HTTP_ACCEPT="application/json").status_code
        self.assertEqual(move("new"), 403)
        grant("kitchen.update")
        self.assertEqual([move(stage) for stage in ("new", "new", "preparing", "ready")], [200, 409, 200, 200])
        self.assertEqual(KitchenTicketMaster.objects.get().status, "served")
        from .models import POSAction
        self.assertEqual(list(POSAction.objects.filter(actor_id=member.user_id)
                              .order_by("pk").values_list("kind", flat=True)), ["preparing", "ready", "served"])
        self.assertContains(self.client.get(kitchen), "No tickets in this queue.")

    def test_users_inventory_and_coupons_follow_selected_scope(self):
        response = self.switch({"scope": "organisation"})
        self.assertEqual(response.json()["redirect_url"], reverse("main:dashboard"))
        users = self.client.get(reverse("main:users"))
        self.assertContains(users, "User2")
        self.assertContains(users, "User3")
        inventory = self.client.get(reverse("main:inventory"))
        self.assertContains(inventory, "Outlet A")
        self.assertContains(inventory, "Outlet B")
        coupons = self.client.get(reverse("main:coupons"))
        self.assertContains(coupons, "Coupon A")
        self.assertContains(coupons, "Coupon B")
        self.assertEqual(self.client.get(reverse("main:dashboard")).status_code, 200)
        dashboard = self.client.get(reverse("main:dashboard"))
        for route in ("dashboard", "categories", "items", "inventory", "users", "permissions", "store-settings", "payment-types", "organisation-settings"):
            self.assertContains(dashboard, reverse("main:" + route))
        self.assertNotContains(dashboard, reverse("main:pos"))
        self.switch({"outlet_id": self.a.pk})
        users = self.client.get(reverse("main:users"))
        self.assertContains(users, "User2")
        self.assertNotContains(users, "User3")
        coupons = self.client.get(reverse("main:coupons"))
        self.assertContains(coupons, "Coupon A")
        self.assertNotContains(coupons, "Coupon B")
        self.switch({"outlet_id": self.b.pk})
        users = self.client.get(reverse("main:users"))
        self.assertContains(users, "User3")
        self.assertNotContains(users, "User2")
        coupons = self.client.get(reverse("main:coupons"))
        self.assertContains(coupons, "Coupon B")
        self.assertNotContains(coupons, "Coupon A")
        inventory = self.client.get(reverse("main:inventory"))
        self.assertContains(inventory, "7.000")
        self.assertNotContains(inventory, "3.000")

    def test_removed_overview_route(self):
        self.assertEqual(self.client.get("/main/organisation-overview/").status_code, 404)

    @override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    def test_item_tax_settings_and_classification_survive_a_gst_pause(self):
        from .models import (
            HsnSacMaster, HsnSacTaxRateMaster, MenuItemMaster,
            OrganisationGSTSettingsMaster, PermissionMaster,
        )

        for code in ("products.manage", "settings.manage"):
            permission = PermissionMaster.objects.create(code=code, name=code, module="Test")
            self.membership.role.permissions.add(permission)

        # Goods classification search applies to non-restaurant workspaces.
        self.org.business_category = "Retail & Grocery"
        self.org.save(update_fields=["business_category"])

        tax_url = reverse("main:tax")
        self.assertEqual(self.client.get(tax_url).status_code, 200)
        self.assertFalse(OrganisationGSTSettingsMaster.objects.filter(organisation=self.org).exists())
        preferences = {
            "action": "save_billing_preferences", "enable_non_gst_billing": "on",
            "default_billing_mode": "non_gst", "price_mode": "exclusive",
        }
        self.client.post(tax_url, {**preferences, "enable_gst_billing": "on"})

        classification = HsnSacMaster.objects.create(
            code="1234", classification_type="goods", description="Test product",
            search_keywords=["sample pizza"],
        )
        rate = HsnSacTaxRateMaster.objects.create(
            hsn_sac=classification, gst_rate=5, effective_from=timezone.localdate(),
        )
        response = self.client.get(reverse("main:search_hsn_sac"), {"q": "sample pizza"})
        self.assertEqual(response.json()["results"][0]["id"], rate.pk)
        other = HsnSacMaster.objects.create(
            code="5678", classification_type="goods", description="Desk lamp",
            search_keywords=["table light"],
        )
        other_rate = HsnSacTaxRateMaster.objects.create(
            hsn_sac=other, gst_rate=5, effective_from=timezone.localdate(),
        )
        response = self.client.get(reverse("main:search_hsn_sac"), {
            "q": "Desk lamp for a pizza counter", "name": "Desk lamp",
        })
        self.assertEqual(response.json()["results"][0]["id"], other_rate.pk)

        item = MenuItemMaster.objects.get(organisation=self.org)
        item.apply_gst = True
        item.hsn_sac_tax_rate = rate
        item.save()
        items_url = reverse("main:items")
        self.assertEqual(self.client.get(items_url).context["items"][0].price_details["final_price"], Decimal("1.05"))

        self.client.post(tax_url, preferences)
        self.assertEqual(self.client.get(items_url).context["items"][0].price_details["final_price"], Decimal("1.00"))
        edited = self.client.post(
            reverse("main:edit_item", args=[item.pk]),
            {"name": "Updated item", "category": item.category_id, "selling_price": "2", "track_inventory": "on"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertTrue(edited.json()["success"], edited.json())
        item.refresh_from_db()
        self.assertEqual(item.name, "Updated item")
        self.assertEqual(item.hsn_sac_tax_rate_id, rate.pk)
        self.assertTrue(item.apply_gst)


@override_settings(DEBUG=True, SECURE_SSL_REDIRECT=False)
class PlatformOrganisationAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import (
            CustomerMaster, InvoiceMaster, InvoiceSequenceMaster, OrderMaster,
            OrganisationMaster, OrganisationMembershipMaster, OutletMaster,
            OrganisationPaymentTypeMaster, OrderPaymentMaster, RoleMaster, SubscriptionMaster, UserMaster,
        )

        cls.superuser = UserMaster.objects.create_superuser("platform-admin", password="test-password")
        cls.owner = UserMaster.objects.create_user("organisation-owner", password="test-password")
        cls.organisation = OrganisationMaster.objects.create(name="First shop")
        cls.other_organisation = OrganisationMaster.objects.create(name="Second shop")
        for organisation in (cls.organisation, cls.other_organisation):
            role = RoleMaster.objects.create(
                organisation=organisation, name="Owner", code="owner", is_system=True,
            )
            OrganisationMembershipMaster.objects.create(
                organisation=organisation, user=cls.owner, role=role,
            )
        cls.outlet = OutletMaster.objects.create(organisation=cls.organisation, name="Main outlet")
        cls.other_outlet = OutletMaster.objects.create(organisation=cls.other_organisation, name="Other outlet")
        cls.subscription = SubscriptionMaster.objects.create(
            organisation=cls.organisation, ends_at=timezone.now() + timedelta(days=3),
        )
        SubscriptionMaster.objects.create(
            organisation=cls.other_organisation, ends_at=timezone.now() + timedelta(days=7),
        )
        cls.customer = CustomerMaster.objects.create(
            organisation=cls.organisation, name="Test customer", phone_number="0000000001",
        )
        cls.order = OrderMaster.objects.create(
            organisation=cls.organisation, outlet=cls.outlet, created_by=cls.owner,
            customer=cls.customer, status=OrderMaster.Status.COMPLETED,
        )
        sequence = InvoiceSequenceMaster.objects.create(
            organisation=cls.organisation, series_key="TEST", financial_year="2026-27",
        )
        cls.invoice = InvoiceMaster.objects.create(order=cls.order, sequence=sequence, number="TEST1")
        cash = OrganisationPaymentTypeMaster.objects.create(
            organisation=cls.organisation, name="Cash", category="cash",
        )
        cls.payment = OrderPaymentMaster.objects.create(
            order=cls.order, payment_type=cash, method_name="Cash", method_category="cash", amount=1,
        )

    def workspace_url(self, key=None, record=None, *, create=False):
        args = [self.organisation.pk]
        if key is None:
            return reverse("admin:minty_organisation", args=args)
        args.append(key)
        if record is not None:
            return reverse("admin:minty_record", args=[*args, record])
        return reverse("admin:minty_create" if create else "admin:minty_section", args=args)

    def test_pos_logs_import_access_and_export(self):
        from django.core.management import call_command
        from io import StringIO
        from .models import POSAction

        self.order.completed_at = timezone.now()
        self.order.total = Decimal("1.00")
        self.order.delivery_address = "private address"
        self.order.save()
        for _ in range(2):
            call_command("backfill_pos_logs", stdout=StringIO())
        self.assertEqual(POSAction.objects.count(), 4)
        self.assertIsNone(POSAction.objects.get(kind="checkout").actor_id)
        self.assertEqual(POSAction.objects.get(kind="created").actor_id, self.owner.pk)
        url = reverse("admin:pos_logs")
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post(url, {"export": "csv"}).status_code, 302)
        self.client.force_login(self.superuser)
        response = self.client.get(url, {"q": self.order.public_id})
        self.assertContains(response, "Historical")
        self.assertContains(response, "TEST1")
        self.assertNotContains(response, "private address")
        self.assertEqual(self.client.post(url + "?start=2026-05-05&end=2026-01-01",
                                          {"export": "csv"}).status_code, 400)
        self.assertEqual(self.client.post(url + "?unknown=1", {"export": "csv"}).status_code, 400)
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.superuser)
        self.assertEqual(strict.post(url, {"export": "csv"}).status_code, 403)

    def test_pos_logs_keyset_filters_csv_safety_and_query_bound(self):
        import csv
        from io import StringIO
        from .pos_activity import event, Kind
        from .models import POSAction
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        instant = timezone.now()
        self.organisation.name = " =1+2"
        self.organisation.save()
        self.order.coupon_code = "MINT"
        events = [event(self.order, self.owner, Kind.UPDATED, at=instant) for _ in range(107)]
        events.append(event(self.order, self.owner, Kind.CANCELLED))
        POSAction.objects.bulk_create(events)
        self.client.force_login(self.superuser)
        url = reverse("admin:pos_logs")
        query = {"org": f"#{self.organisation.pk}", "user": self.owner.username,
                 "action": "updated", "outlet": self.outlet.code, "coupon": "MINT",
                 "start": timezone.localdate().isoformat(), "end": timezone.localdate().isoformat()}
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url, query)
        self.assertEqual(len(response.context["rows"]), 25)
        self.assertEqual(len([q for q in captured if 'pos_action' in q["sql"]]), 1)
        second = self.client.get(url + response.context["following"])
        self.assertFalse(set(response.context["rows"]) & set(second.context["rows"]))
        self.assertEqual(self.client.get(url + second.context["previous"]).context["rows"], response.context["rows"])
        self.assertEqual(self.client.get(url, {"cursor":"invalid"}).status_code, 400)
        self.assertFalse(self.client.get(url, {"org": f"#{self.other_organisation.pk}"}).context["rows"])

        def export(path):
            result = self.client.post(path, {"export": "csv"})
            self.assertTrue(result.streaming)
            self.assertIn("no-store", result["Cache-Control"])
            with self.assertNumQueries(2):
                data = b"".join(result.streaming_content)
            return list(csv.DictReader(StringIO(data.decode("utf-8-sig"))))

        filtered = export(response.context["export_url"])
        self.assertEqual(len(filtered), 107)
        self.assertEqual(len({row["Event ID"] for row in filtered}), 107)
        self.assertTrue(filtered[0]["Organisation"].startswith("'"))
        self.assertEqual(len(export(url)), 108)

    def test_pos_provider_journal_deduplicates_callbacks(self):
        from .payment_confirmation import record_settlement, record_refund
        from .models import POSAction

        values = dict(organisation_id=self.organisation.pk, outlet_id=self.outlet.pk,
                      payment_type_id=self.payment.payment_type_id, order_id=self.order.public_id,
                      amount=Decimal("5.00"), currency="INR")
        for _ in range(2):
            record_settlement("test", "SETTLED", values)
            record_refund("test", "REFUND", "SETTLED", {**values, "amount": Decimal("2.10")})
        self.assertEqual(POSAction.objects.get(kind="settled").amount, Decimal("5.00"))
        self.assertEqual(POSAction.objects.get(kind="refund").amount, Decimal("2.10"))
        self.assertEqual(POSAction.objects.count(), 2)

    def test_trial_and_email_settings_are_isolated(self):
        from .models import PlatformSettingMaster
        self.client.force_login(self.superuser)
        trial = reverse("admin:minty_trial_settings")
        email = reverse("admin:main_platformsettingmaster_change", args=[1])
        self.assertContains(self.client.get(trial), 'id="id_trial_days"')
        self.assertNotContains(self.client.get(trial), 'id="id_activation_email_body"')
        self.assertContains(self.client.get(email), 'id="id_activation_email_body"')
        self.assertNotContains(self.client.get(email), 'id="id_trial_days"')
        self.assertEqual(self.client.post(trial, {"trial_days": "0"}).status_code, 200)
        self.assertEqual(self.client.post(trial, {"trial_days": "14", "activation_email_enabled": ""}).status_code, 302)
        current = PlatformSettingMaster.get_settings()
        self.assertTrue(current.activation_email_enabled)
        self.assertEqual(current.trial_days, 14)
        form = self.client.get(email).context["adminform"].form
        data = {name: form[name].value() for name in form.fields}
        data.update(trial_days=2, activation_email_subject="Plan active")
        self.assertEqual(self.client.post(email, data).status_code, 302)
        current.refresh_from_db()
        self.assertEqual(current.trial_days, 14)
        self.assertEqual(current.activation_email_subject, "Plan active")

    def test_paid_deadline_window_and_scheduled_mail(self):
        from .models import PlanMaster, EmailDelivery
        from .management.commands.run_platform_email_worker import Command
        from django.core import mail
        from .models import PlatformSettingMaster
        self.client.force_login(self.superuser)
        plan = PlanMaster.objects.create(name="Week", code="week", price=100, billing_days=7)
        self.organisation.email = "billing@example.com"
        self.organisation.save(update_fields=["email"])
        start = timezone.now().replace(microsecond=0) + timedelta(hours=1)
        self.assertEqual(self.client.post(self.workspace_url("plans", create=True), {
            "workspace_record": "new", "plan": plan.pk, "amount_paid": 100,
            "payment_reference": "WEEK-TEST", "starts_at": start.isoformat(),
        }).status_code, 302)
        self.assertEqual(EmailDelivery.objects.get(kind="plan_activation").available_at, start)
        worker = Command()
        worker.send_activations(PlatformSettingMaster.get_settings())
        self.assertFalse(mail.outbox)
        page = self.client.get(reverse("admin:index"))
        self.assertContains(page, "Plan deadlines")
        self.assertFalse(page.context["platform_overview"]["plans"])
        with patch("django.utils.timezone.now", return_value=start):
            self.assertEqual(len(self.client.get(reverse("admin:index")).context["platform_overview"]["plans"]), 1)
            worker.send_activations(PlatformSettingMaster.get_settings())
            self.assertEqual(len(mail.outbox), 1)
            self.organisation.is_active = False
            self.organisation.save(update_fields=["is_active"])
            self.assertFalse(self.client.get(reverse("admin:index")).context["platform_overview"]["plans"])

    def test_directory_and_organisation_settings(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:index"), {"q": self.organisation.organisation_id})
        self.assertContains(response, self.workspace_url())
        self.assertEqual(list(response.context["page"]), [self.organisation])
        self.assertContains(self.client.get(reverse("admin:main_organisationmaster_changelist")), self.workspace_url())
        home = self.client.get(self.workspace_url())
        self.assertContains(home, "Billing defaults")
        self.assertContains(home, self.workspace_url("outlets"))
        self.assertNotContains(home, self.other_organisation.name)
        outlets = self.client.get(self.workspace_url("outlets"))
        self.assertContains(outlets, self.outlet.name)
        self.assertNotContains(outlets, self.other_outlet.name)
        self.assertEqual(self.client.get(self.workspace_url("outlets", self.other_outlet.pk)).status_code, 404)
        self.assertEqual(self.client.get(self.workspace_url("outlet-print", self.other_outlet.pk)).status_code, 404)

    def test_pos_defaults_and_outlet_inheritance(self):
        from .models import OrganisationPOSSettingsMaster, OutletPOSSettingsMaster

        self.client.force_login(self.superuser)
        url = self.workspace_url("pos", create=True)
        form = self.client.get(url).context["adminform"].form
        self.assertTrue(form["enable_dine_in"].value())
        self.assertTrue(form["enable_takeaway"].value())
        self.assertFalse(OrganisationPOSSettingsMaster.objects.exists())
        data = {"workspace_record": "new", "enable_delivery": "on"}
        self.assertEqual(self.client.post(url, {**data, "organisation": self.other_organisation.pk}).status_code, 403)
        self.assertRedirects(self.client.post(url, data), self.workspace_url())
        default = OrganisationPOSSettingsMaster.objects.get(organisation=self.organisation)
        self.assertTrue(default.enable_delivery)
        self.assertContains(self.client.get(self.workspace_url()), self.workspace_url("pos", default.pk))
        outlet_url = self.workspace_url("outlet-pos", self.outlet.pk)
        body = {"workspace_record": "new", "enable_delivery": "false", "enable_takeaway": "unknown"}
        self.assertEqual(self.client.post(outlet_url, {**body, "outlet": self.other_outlet.pk}).status_code, 403)
        self.assertRedirects(self.client.post(outlet_url, body), self.workspace_url("outlets"))
        local = OutletPOSSettingsMaster.objects.get(outlet=self.outlet)
        self.assertIsNone(local.enable_takeaway)
        self.assertIs(local.enable_delivery, False)
        self.assertEqual(self.client.post(outlet_url, body).status_code, 403)
        self.assertFalse(OutletPOSSettingsMaster.objects.filter(outlet=self.other_outlet).exists())

    def test_scoped_form_and_lookup_reject_foreign_relations(self):
        self.client.force_login(self.superuser)
        lookup = reverse("admin:minty_choices", args=[self.organisation.pk, "outletmaster"])
        choices = self.client.get(lookup).json()["results"]
        self.assertEqual([row["id"] for row in choices], [str(self.outlet.pk)])
        member = self.organisation.memberships.get()
        form = self.workspace_url("access", create=True)
        response = self.client.post(form, {"workspace_record": "new", "membership": member.pk,
                                           "outlet": self.other_outlet.pk, "is_active": "on"})
        self.assertIn("outlet", response.context["adminform"].form.errors)
        self.assertFalse(member.outlet_assignments.exists())
        self.assertRedirects(self.client.post(form, {"workspace_record": "new", "membership": member.pk,
                                                     "outlet": self.outlet.pk}), self.workspace_url("access"))
        self.assertTrue(member.outlet_assignments.filter(outlet=self.outlet).exists())
        role = self.other_organisation.roles.get()
        url = self.workspace_url("roles", role.pk)
        self.assertEqual(self.client.post(url, {"workspace_record": role.pk, "name": "Changed",
                                               "code": "staff"}).status_code, 404)
        role.refresh_from_db()
        self.assertEqual(role.name, "Owner")

    def test_validation_and_read_only_records(self):
        self.client.force_login(self.superuser)
        url = self.workspace_url("tax", create=True)
        response = self.client.post(url, {"workspace_record": "new", "default_billing_mode": "gst",
                                          "price_mode": "exclusive", "enable_non_gst_billing": "on"})
        self.assertContains(response, "GST billing must be enabled")
        for key, obj in (("orders", self.order), ("payments", self.payment), ("invoices", self.invoice),
                         ("customers", self.customer), ("methods", self.payment.payment_type)):
            with self.subTest(key=key):
                detail = self.workspace_url(key, obj.pk)
                self.assertContains(self.client.get(self.workspace_url(key)), detail)
                self.assertNotContains(self.client.get(detail), "Save changes")
                self.assertEqual(self.client.post(detail, {"workspace_record": obj.pk}).status_code, 403)
                self.assertEqual(self.client.get(self.workspace_url(key, create=True)).status_code, 403)

    def test_workspace_requires_platform_admin_and_csrf(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.client.force_login(self.owner)
        for url in (self.workspace_url(), self.workspace_url("members"),
                    reverse("admin:minty_choices", args=[self.organisation.pk, "rolemaster"])):
            self.assertEqual(self.client.get(url).status_code, 302)
        client = self.client_class(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        self.assertEqual(client.post(self.workspace_url("pos", create=True), {"workspace_record": "new"}).status_code, 403)

    def test_scoped_print_preferences_and_profile_return(self):
        from .models import OrganisationPrintSettingsMaster, OutletPrintSettingsMaster

        self.client.force_login(self.superuser)
        url = self.workspace_url("print", create=True)
        body = {"workspace_record": "new", "paper_size": "58mm", "bill_type": "thermal",
                "print_method": "browser", "template_style": "simple", "number_of_copies": 1}
        self.assertRedirects(self.client.post(url, body), self.workspace_url())
        defaults = OrganisationPrintSettingsMaster.objects.get(organisation=self.organisation)
        self.assertEqual(defaults.paper_size, "58mm")
        local = self.workspace_url("outlet-print", self.outlet.pk)
        self.assertRedirects(self.client.post(local, {"workspace_record": "new", "paper_size": "80mm"}),
                             self.workspace_url("outlets"))
        override = OutletPrintSettingsMaster.objects.get(outlet=self.outlet)
        self.assertEqual(override.paper_size, "80mm")
        self.assertIsNone(override.auto_print_bill)
        self.assertFalse(OutletPrintSettingsMaster.objects.filter(outlet=self.other_outlet).exists())
        self.assertContains(self.client.get(self.workspace_url("outlets")), "Custom")
        profile = self.workspace_url("profile", self.organisation.pk)
        self.assertRedirects(self.client.post(profile, {
            "workspace_record": self.organisation.pk, "name": "Updated shop", "is_active": "on",
            "organisation_id": self.organisation.organisation_id,
        }), self.workspace_url())
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.name, "Updated shop")

    def test_scoped_coupon_outlets_and_independent_tabs(self):
        self.client.force_login(self.superuser)
        other = reverse("admin:minty_organisation", args=[self.other_organisation.pk])
        self.client.get(other)
        response = self.client.get(self.workspace_url("coupons", create=True))
        choices = response.context["adminform"].form.fields["applicable_outlets"]
        self.assertEqual(list(choices.queryset), [self.outlet])
        self.assertIn(self.outlet, choices.clean([self.outlet.pk]))
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            choices.clean([self.other_outlet.pk])
        other_outlets = reverse("admin:minty_section", args=[self.other_organisation.pk, "outlets"])
        self.assertNotContains(self.client.get(other_outlets), self.outlet.name)
        self.assertContains(self.client.get(self.workspace_url("outlets")), self.outlet.name)

    def test_superuser_can_create_and_update_organisation(self):
        from .models import OrganisationMaster

        self.assertTrue(self.client.login(username=self.superuser.username, password="test-password"))
        fields = {"name": "New shop", "organisation_id": "MKTESTSHOP", "is_active": "on"}
        changelist = reverse("admin:main_organisationmaster_changelist")
        response = self.client.post(reverse("admin:main_organisationmaster_add"), fields)
        self.assertRedirects(response, changelist)
        organisation = OrganisationMaster.objects.get(organisation_id="MKTESTSHOP")

        url = reverse("admin:main_organisationmaster_change", args=[organisation.pk])
        response = self.client.post(url, {**fields, "name": "Renamed shop"})
        self.assertRedirects(response, changelist)
        organisation.refresh_from_db()
        self.assertEqual(organisation.name, "Renamed shop")

    def test_archive_and_restore_preserve_records_and_control_workspace_access(self):
        self.client.force_login(self.superuser)
        url = reverse("admin:main_organisationmaster_changelist")
        data = {"action": "archive_selected_organisations", "_selected_action": [self.organisation.pk]}
        preview = self.client.post(url, data)
        self.assertContains(preview, "Archiving stops workspace access")
        self.assertContains(preview, self.organisation.name)
        self.organisation.refresh_from_db()
        self.assertTrue(self.organisation.is_active)

        self.assertRedirects(self.client.post(url, {**data, "confirm_archive": "yes"}), url)
        self.organisation.refresh_from_db()
        self.assertFalse(self.organisation.is_active)
        for obj in (self.outlet, self.customer, self.order, self.invoice, self.payment, self.subscription):
            self.assertTrue(type(obj).objects.filter(pk=obj.pk).exists())

        def workspace_response(organisation, outlet):
            workspace_client = self.client_class()
            workspace_client.force_login(self.owner)
            session = workspace_client.session
            session["active_membership_id"] = organisation.memberships.get(user=self.owner).pk
            session["active_outlet_id"] = outlet.pk
            session.save()
            return workspace_client.get(reverse("main:pos"))

        archived = workspace_response(self.organisation, self.outlet)
        self.assertEqual(archived.url, reverse("main:auth"))
        self.assertEqual(workspace_response(self.other_organisation, self.other_outlet).status_code, 200)

        response = self.client.post(reverse("admin:main_organisationmaster_change", args=[self.organisation.pk]), {
            "name": self.organisation.name, "organisation_id": self.organisation.organisation_id, "is_active": "on",
        })
        self.assertRedirects(response, url)
        self.assertEqual(workspace_response(self.organisation, self.outlet).status_code, 200)

    def test_permanent_delete_is_unavailable_through_admin(self):
        self.client.force_login(self.superuser)
        url = reverse("admin:main_organisationmaster_delete", args=[self.organisation.pk])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)

        url = reverse("admin:main_organisationmaster_changelist")
        response = self.client.post(url, {
            "action": "delete_selected", "post": "yes", "_selected_action": [self.organisation.pk],
        })
        self.assertEqual(response.status_code, 302)
        self.organisation.refresh_from_db()
        self.assertTrue(self.organisation.is_active)
        self.assertTrue(type(self.invoice).objects.filter(pk=self.invoice.pk).exists())

    def test_individual_billing_deletion_stays_protected(self):
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.order.delete()

    def test_archived_organisation_is_excluded_from_plan_and_welcome_emails(self):
        from io import StringIO
        from django.core.management import call_command
        from .management.commands.run_platform_email_worker import Command
        from .models import PlatformSettingMaster

        platform = PlatformSettingMaster.get_settings()
        platform.expiry_reminder_enabled = True
        platform.save(update_fields=["expiry_reminder_enabled"])
        organisation = self.organisation
        organisation.email = organisation.pending_welcome_email = "test@example.com"
        organisation.save(update_fields=["email", "pending_welcome_email"])

        output = StringIO()
        call_command("send_plan_expiry_reminders", dry_run=True, stdout=output)
        self.assertIn("1 candidate reminders", output.getvalue())

        self.client.force_login(self.superuser)
        self.client.post(reverse("admin:main_organisationmaster_changelist"), {
            "action": "archive_selected_organisations", "confirm_archive": "yes",
            "_selected_action": [organisation.pk],
        })
        output = StringIO()
        call_command("send_plan_expiry_reminders", dry_run=True, stdout=output)
        self.assertIn("0 candidate reminders", output.getvalue())
        with patch("main.management.commands.run_platform_email_worker.transactional_email") as welcome:
            Command().send_welcome_emails(platform)
        welcome.assert_not_called()

    def test_workspace_owner_with_django_staff_flag_cannot_log_in_to_platform_admin(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        response = self.client.post(reverse("admin:login"), {
            "username": self.owner.username, "password": "test-password",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertNotIn("_auth_user_id", self.client.session)

        self.client.force_login(self.owner)
        url = reverse("admin:main_organisationmaster_delete", args=[self.organisation.pk])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 302)
        self.assertTrue(type(self.organisation).objects.filter(pk=self.organisation.pk).exists())

    def test_owner_and_staff_permissions_follow_membership_scope(self):
        from .access_control import has_permission
        from .models import PermissionMaster, RoleMaster

        membership = self.organisation.memberships.get(user=self.owner)
        self.assertTrue(has_permission(membership, "finance.view"))

        staff_role = RoleMaster.objects.create(organisation=self.organisation, name="Staff", code="staff")
        staff_role.permissions.add(PermissionMaster.objects.get_or_create(
            code="orders.view", defaults={"name": "View orders", "module": "Orders"},
        )[0])
        membership.role = staff_role
        self.assertTrue(has_permission(membership, "orders.view"))
        self.assertFalse(has_permission(membership, "finance.view"))

        membership.role = self.other_organisation.roles.get(code="owner")
        self.assertFalse(has_permission(membership, "finance.view"))

    def test_activate_plan_from_workspace_and_renew(self):
        from .models import PlanMaster
        from .access_control import get_valid_subscription

        self.client.force_login(self.superuser)
        url = self.workspace_url("plans", create=True)
        plan = PlanMaster.objects.create(name="Monthly", code="month", price=299, billing_days=30)
        response = self.client.get(url)
        self.assertContains(response, 'data-days="30"')
        self.assertNotContains(response, 'id="id_status"')
        start = timezone.localtime().replace(microsecond=0) + timedelta(minutes=1)
        body = {"plan": plan.pk, "amount_paid": "299", "payment_reference": "INV-1", "starts_at": start.isoformat(), "ends_at": "2099-12-01",
                "workspace_record": "new", "status": "trial"}
        self.assertRedirects(self.client.post(url, body), self.workspace_url("plans"))
        sub = self.organisation.subscriptions.get(plan=plan)
        self.assertEqual(sub.status, "active")
        self.assertEqual(sub.ends_at, start + timedelta(days=30))
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.ends_at, start)
        self.assertEqual(get_valid_subscription(self.organisation), self.subscription)
        self.assertFalse(sub.is_valid)
        self.assertContains(self.client.post(url, body), "Another subscription overlaps")
        body["starts_at"] = sub.ends_at.isoformat()
        self.assertContains(self.client.post(url, body), "already been used")
        body["payment_reference"] = "INV-2"
        self.assertEqual(self.client.post(url, body).status_code, 302)
        self.assertEqual(self.organisation.subscriptions.filter(plan=plan).count(), 2)
        self.assertEqual(self.organisation.subscriptions.filter(license__source="payment").count(), 2)
        self.assertEqual(self.subscription.license.expires_at, start)
        self.assertEqual(self.other_organisation.subscriptions.count(), 1)

    def test_immediate_activation_archived_org_and_plan_change(self):
        from .access_control import get_valid_subscription
        from .models import PlanMaster

        self.client.force_login(self.superuser)
        plan = PlanMaster.objects.create(name="Basic", code="basic", price=299, billing_days=28)
        alternate = PlanMaster.objects.create(name="Extended", code="extended", price=299, billing_days=90)
        self.subscription.starts_at = timezone.now() - timedelta(days=1)
        self.subscription.save()
        start = timezone.localtime().replace(microsecond=0)
        data = {"workspace_record": "new", "amount_paid": "299", "payment_reference": "R-22", "plan": plan.pk, "starts_at": start.strftime("%Y-%m-%dT%H:%M:%S")}
        url = self.workspace_url("plans", create=True)
        self.organisation.is_active = False
        self.organisation.save()
        self.assertContains(self.client.post(url, data), "Restore this organisation")
        self.organisation.is_active = True
        self.organisation.save()
        self.assertRedirects(self.client.post(url, data), self.workspace_url("plans"))
        sub = get_valid_subscription(self.organisation)
        self.assertEqual(sub.plan_id, plan.pk)
        self.assertEqual(sub.ends_at, start + timedelta(days=28))
        body = {**data, "plan": alternate.pk, "status": "active", "workspace_record": sub.pk}
        self.assertEqual(self.client.post(self.workspace_url("plans", sub.pk), body).status_code, 302)
        sub.refresh_from_db()
        self.assertEqual(sub.ends_at, start + timedelta(days=28))
        self.assertEqual(sub.plan_id, plan.pk)

    def test_plan_shortcut_and_validation(self):
        from .models import PlanMaster
        self.client.force_login(self.superuser)
        plan = PlanMaster.objects.create(name="Ten days", code="ten", price=299, billing_days=10)
        url = reverse("admin:main_subscriptionmaster_add") + f"?plan={plan.pk}"
        self.assertContains(self.client.get(reverse("admin:main_planmaster_changelist")), url)
        data = {"plan": plan.pk, "organisation": self.organisation.pk,
                "starts_at": (timezone.localtime() + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")}
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertContains(self.client.post(url, dict(data, payment_reference="UPI-123", amount_paid=99)), "amount collected")
        data.update(payment_reference="UPI-123", amount_paid=299)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        sub = self.organisation.subscriptions.get(plan=plan)
        self.assertEqual(sub.ends_at - sub.starts_at, timedelta(days=10))
        plan.billing_days = 50
        plan.save()
        edit = self.workspace_url("plans", sub.pk)
        data.update(workspace_record=sub.pk, status="active")
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        sub.refresh_from_db()
        self.assertEqual(sub.ends_at - sub.starts_at, timedelta(days=10))
        plan.is_active = False
        plan.save()
        url = self.workspace_url("plans", create=True)
        self.assertNotContains(self.client.get(url), "Ten days")
        self.assertEqual(self.client.post(url, {**data, "workspace_record": "new"}).status_code, 200)
        self.assertEqual(self.client.post(url, {**data, "workspace_record": "new",
                                               "organisation": self.other_organisation.pk}).status_code, 403)
        self.assertEqual(self.organisation.subscriptions.filter(plan=plan).count(), 1)

    def test_contact_and_category_validation_across_profile_forms(self):
        from .organisation_settings import OrganisationSettingsForm
        from .services.restaurant import enabled

        self.client.force_login(self.superuser)
        url = self.workspace_url("profile", self.organisation.pk)
        body = {"name": "Shop", "workspace_record": self.organisation.pk, "is_active": "on",
                "organisation_id": self.organisation.organisation_id,
                "business_category": "Café / Restaurant", "email": " Owner@Example.com "}
        self.assertContains(self.client.get(url), '<select name="business_category"')
        self.assertEqual(self.client.post(url, body).status_code, 302)
        self.organisation.refresh_from_db()
        self.assertEqual(self.organisation.email, "owner@example.com")
        self.assertTrue(enabled(self.organisation))
        self.assertEqual(self.client.post(url, {**body, "business_category": "Custom food 123"}).status_code, 200)
        self.assertContains(self.client.post(reverse("admin:main_organisationmaster_add"), {
            "name": "Another shop", "organisation_id": "MKNEW1", "email": "OWNER@example.com",
        }), "already associated")
        self.assertTrue(OrganisationSettingsForm(instance=self.other_organisation).fields["email"].disabled)
        for category in ("Restaurant", "Café / Restaurant", "Restaurant & Café", "Café", "Bakery / Food business"):
            self.assertTrue(enabled(SimpleNamespace(business_category=category)))
        self.assertFalse(enabled(SimpleNamespace(business_category="Retail & Grocery")))
        self.other_organisation.business_category = "Custom legacy"
        form = OrganisationSettingsForm(instance=self.other_organisation)
        self.assertIn("Custom legacy", str(form["business_category"]))
        self.assertTrue(form.fields["business_category"].disabled)

    def test_one_owner_identity_preserves_cross_org_staff(self):
        from .models import RoleMaster, UserMaster
        self.client.force_login(self.superuser)
        user = UserMaster.objects.create_user("shop-user", login_email="person@example.com")
        self.other_organisation.memberships.create(user=user, role=self.other_organisation.roles.get(code="owner"))
        profile = self.workspace_url("profile", self.organisation.pk)
        self.assertContains(self.client.post(profile, {"name": "Store", "email": "PERSON@example.com",
                                                        "organisation_id": self.organisation.organisation_id,
                                                        "workspace_record": self.organisation.pk}), "already associated")
        url = self.workspace_url("members", create=True)
        data = {"workspace_record": "new", "user": user.pk, "is_active": "on",
                "role": self.organisation.roles.get(code="owner").pk}
        self.assertContains(self.client.post(url, data), "already owns another organisation")
        staff = RoleMaster.objects.create(organisation=self.organisation, code="staff", name="Staff")
        self.assertEqual(self.client.post(url, {**data, "role": staff.pk}).status_code, 302)
        self.assertTrue(self.organisation.memberships.filter(user=user, role=staff).exists())

    def test_setup_rechecks_email_and_category_before_creating(self):
        from .models import OrganisationMaster, UserMaster
        url = reverse("main:complete_organisation_setup")

        def setup(email, mobile="9876543210"):
            session = self.client.session
            session["pending_admin_email"] = email
            session["pending_admin_expires_at"] = (timezone.now() + timedelta(minutes=5)).timestamp()
            session.save()
            return self.client.post(url, {"mobile_number": mobile, "org_name": "Mint Café"},
                                    content_type="application/json")

        self.organisation.email = "mint@example.com"
        self.organisation.is_active = False
        self.organisation.save()
        self.assertEqual(setup("MINT@example.com").status_code, 409)
        self.assertFalse(UserMaster.objects.filter(login_email="mint@example.com").exists())
        self.assertEqual(setup("fresh@example.com", "").status_code, 400)
        self.assertEqual(setup("fresh@example.com", "+91 98765-43210").status_code, 200)
        self.client.logout()
        self.assertEqual(setup("Fresh@Example.com").status_code, 409)
        created = OrganisationMaster.objects.get(name="Mint Café")
        self.assertEqual(created.business_category, "Café / Restaurant")
        self.assertEqual((created.email, created.phone_number), ("fresh@example.com", "9876543210"))
        trial = created.subscriptions.get()
        self.assertEqual(trial.ends_at - trial.starts_at, timedelta(days=10))
        self.assertTrue(all(getattr(trial.license, key) for key in trial.license.FEATURES))
        self.assertFalse(any(getattr(trial.license, key) for key in trial.license.LIMITS))
