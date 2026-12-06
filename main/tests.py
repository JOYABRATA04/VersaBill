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

    def switch(self, payload):
        import json
        return self.client.post(reverse("main:switch_outlet"), data=json.dumps(payload), content_type="application/json")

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
        coupon = CouponMaster.objects.create(organisation=self.org, name="Ten", discount_value=10, valid_from=timezone.now()-timedelta(days=1), valid_until=timezone.now()+timedelta(days=1))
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
        payload['code'] = 'INVALID'
        self.assertEqual(self.client.post(reverse('main:pos_quote'), json.dumps(payload), content_type='application/json').status_code, 400)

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
