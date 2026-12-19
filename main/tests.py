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
        self._post_bill(bill, status=400)
        self.assertNotContains(self.client.get(reverse("main:pos")), 'id="sendKitchen"')
        sent = self._post_bill(self._kitchen_bill(send_kot=True))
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
