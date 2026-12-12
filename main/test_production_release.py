import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from time import time
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import ConnectionError

from . import models
from .inventory_management import adjust_stock_count, record_stock_movement, transfer_stock
from .pos_invoices import tax_components


class CounterFixture:
    def setUp(self):
        self.org = models.OrganisationMaster.objects.create(name="Synthetic counter", business_category="Restaurant")
        self.outlet = models.OutletMaster.objects.create(organisation=self.org, name="Counter")
        self.other_outlet = models.OutletMaster.objects.create(organisation=self.org, name="Store")
        self.user = models.UserMaster.objects.create_user(username="counter", login_email="counter@example.test")
        role = models.RoleMaster.objects.create(organisation=self.org, name="Owner", code="owner")
        self.member = models.OrganisationMembershipMaster.objects.create(
            organisation=self.org, user=self.user, role=role,
        )
        models.SubscriptionMaster.objects.create(
            organisation=self.org, ends_at=timezone.now() + timedelta(days=3),
        )
        self.cash = models.OrganisationPaymentTypeMaster.objects.create(
            organisation=self.org, category="cash", name="Cash",
        )
        self.upi = models.OrganisationPaymentTypeMaster.objects.create(
            organisation=self.org, category="upi", name="UPI", upi_id="counter@example",
        )
        category = models.MenuCategoryMaster.objects.create(organisation=self.org, name="Food")
        self.item = models.MenuItemMaster.objects.create(
            organisation=self.org, category=category, name="Test food",
            selling_price=Decimal("25.01"), track_inventory=True,
        )
        self.balance = models.InventoryStockBalanceMaster.objects.create(
            item=self.item, outlet=self.outlet, quantity_on_hand=10,
        )
        self.client = self.signed_in_client()

    def signed_in_client(self):
        client = Client()
        client.force_login(self.user)
        session = client.session
        session.update({"active_membership_id": self.member.pk, "active_outlet_id": self.outlet.pk})
        session.save()
        return client

    def post(self, action, payload, client=None):
        return (client or self.client).post(reverse(f"main:{action}"), payload, content_type="application/json")

    def cart(self):
        return {
            "outlet_id": str(self.outlet.pk),
            "id": str(uuid4()),
            "items": [{"id": self.item.pk, "quantity": 1}],
            "mode": "walk_in",
        }

    def tender(self, method, amount, **extra):
        return {"method_id": str(method.pk), "category": method.category, "name": method.name,
                "amount": amount, **extra}

    def checkout_payload(self, cart=None):
        cart = cart or self.cart()
        quote = self.post("pos_quote", cart)
        self.assertEqual(quote.status_code, 200, quote.content)
        data = quote.json()
        return {
            **cart,
            "quote_fingerprint": data["quote_fingerprint"],
            "confirmed": True,
            "payments": [self.tender(self.cash, data["total"], received=data["total"])],
        }


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class ProductionReleaseTests(CounterFixture, TestCase):
    def test_auth_dependencies_and_approved_links(self):
        auth = Client().get(reverse("main:auth"))
        self.assertContains(auth, "bootstrap.bundle.min.js")
        self.assertNotContains(auth, "cdn.jsdelivr.net")
        self.assertContains(auth, reverse("privacy_policy"))
        self.assertContains(auth, reverse("terms_of_service"))

    def test_auth_cache_failure_fails_closed(self):
        with patch("main.auth.cache.add", side_effect=ConnectionError("fixture outage")), \
             patch("main.auth._rate_limit", return_value=False), \
             patch("main.auth.mailers.default.send_messages") as send:
            reply = self.post("request_otp", {"email": "person@example.test", "consent": True}, client=Client())
        self.assertEqual(reply.status_code, 503)
        self.assertEqual(reply.headers["Retry-After"], "5")
        send.assert_not_called()

    def test_notification_scope_and_no_demo_payment(self):
        other = models.OrganisationMaster.objects.create(name="Other tenant")
        stranger = models.UserMaster.objects.create_user(username="other-user", login_email="other@example.test")
        models.NotificationMaster.objects.create(organisation=self.org, title="Visible event")
        models.NotificationMaster.objects.create(organisation=self.org, recipient=stranger, title="Other recipient")
        models.NotificationMaster.objects.create(organisation=other, title="Other tenant event")
        page = self.client.get(reverse("main:pos"))
        self.assertContains(page, "Visible event")
        self.assertNotContains(page, "Other recipient")
        self.assertNotContains(page, "Other tenant event")
        self.assertNotContains(page, "VB-2048")

    def test_profile_update_preserves_worker_state_and_archived_row(self):
        stale = models.OrganisationMembershipMaster.objects.select_related("organisation", "role").get(pk=self.member.pk)
        models.OrganisationMaster.objects.filter(pk=self.org.pk).update(pending_welcome_email="queue@example.test")
        with patch("main.access_control.get_active_membership", return_value=stale):
            self.assertEqual(self.client.post(reverse("main:organisation-settings"), {"name": "Updated"}).status_code, 302)
            models.OrganisationMaster.objects.filter(pk=self.org.pk).update(is_active=False)
            self.assertEqual(self.client.post(reverse("main:organisation-settings"), {"name": "Rejected"}).status_code, 404)
        self.org.refresh_from_db()
        self.assertEqual(self.org.name, "Updated")
        self.assertEqual(self.org.pending_welcome_email, "queue@example.test")
        self.assertFalse(self.org.is_active)

    def test_outlet_settings_get_does_not_create_row(self):
        models.OutletSettingsMaster.objects.filter(outlet=self.outlet).delete()
        self.assertEqual(self.client.get(reverse("main:store-settings")).status_code, 200)
        self.assertFalse(models.OutletSettingsMaster.objects.filter(outlet=self.outlet).exists())

    def test_split_checkout_and_exact_replay(self):
        payload = self.checkout_payload()
        payload["payments"] = [
            self.tender(self.cash, "15.00", received="20.00"),
            self.tender(self.upi, "10.01", upi_received=True),
        ]
        first = self.post("pos_checkout", payload)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["change"], "5.00")
        result = self.post("pos_checkout", payload)
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["replayed"])
        changed = {**payload, "note": "Changed request"}
        self.assertEqual(self.post("pos_checkout", changed).status_code, 409)
        self.assertEqual(models.InvoiceMaster.objects.count(), 1)
        self.assertEqual(models.OrderPaymentMaster.objects.count(), 2)
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.quantity_on_hand, Decimal("9"))

    def test_rolls_back_sale_stock_and_payments_on_invoice_error(self):
        payload = self.checkout_payload()
        with patch("main.pos_checkout.issue_invoice", side_effect=ValidationError("Synthetic invoice failure")):
            self.assertEqual(self.post("pos_checkout", payload).status_code, 400)
        self.assertFalse(models.OrderMaster.objects.filter(public_id=payload["id"]).exists())
        self.assertFalse(models.InvoiceMaster.objects.exists())
        self.assertFalse(models.OrderPaymentMaster.objects.exists())
        self.assertFalse(models.InventoryStockMovementMaster.objects.exists())
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.quantity_on_hand, Decimal("10"))

    def test_coupon_redeemed_once_and_gst_rounding_sums(self):
        coupon = models.CouponMaster.objects.create(
            organisation=self.org, name="Ten percent", discount_value=10, per_customer_limit=None,
            valid_from=timezone.now() - timedelta(days=1), valid_until=timezone.now() + timedelta(days=1),
        )
        models.CouponCodeMaster.objects.create(organisation=self.org, coupon=coupon, code="TEST10")
        payload = self.checkout_payload({**self.cart(), "code": "TEST10"})
        first = self.post("pos_checkout", payload)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["total"], "22.51")
        self.assertEqual(self.post("pos_checkout", payload).status_code, 200)
        self.assertEqual(models.CouponRedemptionMaster.objects.count(), 1)
        self.assertEqual(tax_components(Decimal("0.01"), True)["cgst"], "0.01")
        self.assertEqual(tax_components(Decimal("0.01"), True)["sgst"], "0.00")

    def test_gst_checkout_snapshot_keeps_exact_tax_components(self):
        classification = models.HsnSacMaster.objects.create(
            code="9983", classification_type="services", description="Synthetic taxable service",
        )
        rate = models.HsnSacTaxRateMaster.objects.create(
            hsn_sac=classification, gst_rate=Decimal("10"), effective_from=timezone.localdate(),
        )
        registration = models.GSTRegistrationMaster.objects.create(
            organisation=self.org, gstin="27ABCDE1234F1Z2", legal_name="Synthetic restaurant",
            registered_address="Synthetic registered address", state_name="Maharashtra",
        )
        models.OutletGSTRegistrationMaster.objects.create(
            organisation=self.org, outlet=self.outlet, gst_registration=registration,
        )
        models.OrganisationGSTSettingsMaster.objects.create(organisation=self.org)
        self.outlet.default_gst_registration = registration
        self.outlet.save(update_fields=["default_gst_registration"])
        self.item.apply_gst = True
        self.item.hsn_sac_tax_rate = rate
        self.item.save(update_fields=["apply_gst", "hsn_sac_tax_rate"])

        payload = self.checkout_payload()
        denied = self.post("pos_checkout", payload)
        self.assertEqual(denied.status_code, 400, denied.content)
        sale = self.post("pos_checkout", {**payload, "local_supply_confirmed": True})
        self.assertEqual(sale.status_code, 200, sale.content)
        document = models.InvoiceMaster.objects.get().snapshot
        self.assertEqual(document["billing_mode"], "gst")
        self.assertEqual(Decimal(document["total"]), Decimal("27.51"))
        self.assertEqual(Decimal(document["gst_amount"]), Decimal("2.50"))
        self.assertEqual(Decimal(document["cgst"]) + Decimal(document["sgst"]), Decimal("2.50"))

    def test_provider_settlement_replay_and_refund_bounds(self):
        binding = {"sandbox": {"secret": "synthetic-payment-adapter-test-only", "organisation": self.org.pk,
                               "payment_types": [self.upi.pk]}}
        payload = self.checkout_payload()
        payload["payments"] = [self.tender(self.upi, "25.01", reference="SETTLEMENT")]
        event = {"status": "settled", "reference": "SETTLEMENT", "amount": "25.01", "currency": "INR",
                 "order_id": payload["id"], "outlet_id": self.outlet.pk, "payment_type_id": self.upi.pk}

        def settle(data):
            body = json.dumps(data).encode()
            stamp = str(int(time()))
            signature = hmac.new(binding["sandbox"]["secret"].encode(),
                                 b"sandbox." + stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
            return self.client.post(reverse("main:payment_settlement", args=["sandbox"]), body,
                                    content_type="application/json",
                                    headers={"X-VersaBill-Timestamp": stamp, "X-VersaBill-Signature": signature})

        with self.settings(PAYMENT_MERCHANTS=binding):
            self.assertEqual(self.post("pos_checkout", payload).status_code, 409)
            self.assertEqual(settle(event).status_code, 201)
            self.assertEqual(settle(event).status_code, 200)
            self.assertEqual(self.post("pos_checkout", payload).status_code, 200)
            refund = {**event, "status": "refunded", "reference": "REFUND", "original_reference": "SETTLEMENT",
                      "amount": "5.00"}
            self.assertEqual(settle(refund).status_code, 201)
            self.assertEqual(settle(refund).status_code, 200)
            self.assertEqual(settle({**refund, "reference": "EXCESS", "amount": "21.00"}).status_code, 409)
        self.assertEqual(models.PaymentRefund.objects.count(), 1)

    def test_kitchen_reservations_protect_transfer_and_outflows(self):
        order = models.OrderMaster.objects.create(
            organisation=self.org, outlet=self.outlet, created_by=self.user, status="held", mode="takeaway",
        )
        ticket = models.KitchenTicketMaster.objects.create(order=order, number=1)
        models.KitchenTicketItemMaster.objects.create(ticket=ticket, item=self.item, item_name=self.item.name, quantity=8)
        with self.assertRaisesMessage(ValidationError, "unreserved stock"):
            transfer_stock(item=self.item, source_outlet=self.outlet, destination_outlet=self.other_outlet,
                           quantity=3, user=self.user)
        for movement in (models.InventoryStockMovementMaster.WASTAGE, models.InventoryStockMovementMaster.STOCK_OUT):
            with self.assertRaisesMessage(ValidationError, "unreserved stock"):
                record_stock_movement(item=self.item, outlet=self.outlet, movement_type=movement,
                                      quantity=3, user=self.user)
        adjust_stock_count(item=self.item, outlet=self.outlet, physical_count=6, user=self.user)
        self.assertIn("Kitchen reservation shortage", models.InventoryStockMovementMaster.objects.get().notes)

    def test_uncertain_receipt_dispatch_preserves_sale(self):
        sale = self.post("pos_checkout", self.checkout_payload())
        self.assertEqual(sale.status_code, 200, sale.content)
        invoice = models.InvoiceMaster.objects.get()
        models.OrganisationPrintSettingsMaster.objects.create(
            organisation=self.org, print_method="automatic", paper_size="58mm", auto_print_bill=True,
        )
        url = f"{sale.json()['receipt_url']}&output=bluetooth&auto=1"
        auth = self.client.post(url, {"paper_size": "58mm"})
        self.assertEqual(auth.status_code, 200, auth.content)
        dispatch = auth.json()["dispatch"]
        for _ in range(2):
            self.assertEqual(self.client.post(url, {"dispatch": dispatch, "state": "uncertain"}).status_code, 200)
        self.assertEqual(self.client.post(url, {"paper_size": "58mm"}).status_code, 409)
        invoice.refresh_from_db()
        self.assertEqual(invoice.print_requests, 1)
        self.assertEqual(invoice.dispatches.get().state, "uncertain")
        self.assertEqual(models.OrderMaster.objects.get().status, "completed")


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
@skipUnless(connection.vendor == "mysql", "Uses concurrent MySQL transactions and row locking")
class MySQLConcurrencyTests(CounterFixture, TransactionTestCase):
    def test_concurrent_exact_checkout_commits_one_sale(self):
        payload = self.checkout_payload()
        clients = [self.signed_in_client(), self.signed_in_client()]
        barrier = Barrier(2, timeout=10)

        def worker(client):
            try:
                barrier.wait()
                return self.post("pos_checkout", payload, client=client)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(worker, clients))
        self.assertEqual([r.status_code for r in responses], [200, 200], [r.content for r in responses])
        self.assertEqual(models.InvoiceMaster.objects.count(), 1)
        self.assertEqual(models.OrderPaymentMaster.objects.count(), 1)
        self.assertEqual(models.InventoryStockMovementMaster.objects.count(), 1)


    def test_two_stock_outflows_preserve_kitchen_reservations(self):
        order = models.OrderMaster.objects.create(
            organisation=self.org, outlet=self.outlet, created_by=self.user, status="held", mode="takeaway",
        )
        ticket = models.KitchenTicketMaster.objects.create(order=order, number=1)
        models.KitchenTicketItemMaster.objects.create(
            ticket=ticket, item=self.item, item_name=self.item.name, quantity=8,
        )
        barrier = Barrier(2, timeout=10)

        def take_stock(_index):
            try:
                barrier.wait()
                record_stock_movement(
                    item=self.item, outlet=self.outlet, movement_type=models.InventoryStockMovementMaster.STOCK_OUT,
                    quantity=2, user=self.user,
                )
            except ValidationError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(take_stock, range(2))), [False, True])
        self.balance.refresh_from_db()
        self.assertEqual(self.balance.quantity_on_hand, Decimal("8"))
        self.assertEqual(models.InventoryStockMovementMaster.objects.count(), 1)


class DurableDeliveryTests(TransactionTestCase):
    def test_email_provider_runs_outside_transaction_and_single_claim(self):
        from .email_delivery import State, attempt_delivery

        def send(messages):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(messages, ["synthetic"])
            return 1

        outcome = attempt_delivery(kind="test", source_id=1, message="synthetic",
                                   send=send, reconcile=lambda *args: None)
        self.assertEqual(outcome, State.ACCEPTED)
        self.assertIsNone(attempt_delivery(kind="test", source_id=1, message="synthetic",
                                          send=lambda _: self.fail("Duplicate provider send"),
                                          reconcile=lambda *args: None))

    def test_expired_claim_is_visible_with_no_automatic_second_send(self):
        from .email_delivery import State, claim_delivery, expire_claims

        lease = claim_delivery("test", 2, "")
        models.EmailDelivery.objects.filter(pk=lease.pk).update(available_at=timezone.now())
        self.assertEqual(expire_claims(), 1)
        self.assertIsNone(claim_delivery("test", 2, ""))
        lease.refresh_from_db()
        self.assertEqual(lease.state, State.UNCERTAIN)

    def test_known_failure_backs_off_and_timeout_remains_uncertain(self):
        from .email_delivery import State, attempt_delivery

        with patch("main.email_delivery.timezone.now", return_value=timezone.now()) as clock:
            kwargs = {"kind": "test", "source_id": 3, "message": "synthetic",
                      "reconcile": lambda *args: None}
            self.assertEqual(attempt_delivery(**kwargs, send=lambda _: 0), State.PENDING)
            self.assertIsNone(attempt_delivery(**kwargs, send=lambda _: self.fail("Early retry")))
            clock.return_value += timedelta(minutes=2)
            def simulate_timeout(messages):
                raise TimeoutError("Synthetic timeout")

            self.assertEqual(attempt_delivery(**kwargs, send=simulate_timeout), State.UNCERTAIN)
            self.assertIsNone(attempt_delivery(**kwargs, send=lambda _: self.fail("Uncertain delivery replay")))


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class QueueRefreshTests(CounterFixture, TestCase):
    def test_conditional_queue_response_and_scoped_version(self):
        path = reverse("main:kitchen")
        query = {"fragment": "queue", "outlet": self.outlet.pk, "stage": "new"}
        before = self.client.get(path, query)
        self.assertEqual(before.status_code, 200)
        unchanged = self.client.get(path, query, headers={"If-None-Match": before.headers["ETag"]})
        self.assertEqual(unchanged.status_code, 304)
        self.assertEqual(unchanged.content, b"")
        order = models.OrderMaster.objects.create(
            organisation=self.org, outlet=self.outlet, created_by=self.user, status="held", mode="takeaway",
        )
        models.KitchenTicketMaster.objects.create(order=order, number=1, note="New ticket")
        updated = self.client.get(path, query, headers={"If-None-Match": before.headers["ETag"]})
        self.assertContains(updated, "New ticket")
        self.assertNotEqual(updated.headers["ETag"], before.headers["ETag"])
        stale = self.client.get(path, {**query, "outlet": self.other_outlet.pk})
        self.assertEqual(stale.status_code, 409)

    def test_logo_is_decoded_before_storage(self):
        from io import BytesIO

        from django.core.files.base import ContentFile
        from PIL import Image

        from .printing import validate_logo_upload

        with self.assertRaises(ValidationError):
            validate_logo_upload(ContentFile(b"fixture text", name="logo.png"))
        stream = BytesIO()
        Image.new("RGB", (1000, 500), "green").save(stream, format="JPEG")
        logo = validate_logo_upload(ContentFile(stream.getvalue(), name="incoming.jpg"))
        with Image.open(logo) as cleaned:
            self.assertEqual(cleaned.format, "PNG")
            self.assertEqual(cleaned.size, (512, 256))


def redis_test_options(url):
    return {
        alias: {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": url,
            "KEY_PREFIX": f"minty-release-test:{uuid4().hex}:{alias}",
            "OPTIONS": {"socket_connect_timeout": 0.2, "socket_timeout": 0.2},
        }
        for alias in ("default", "security")
    }


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class RedisReleaseTests(CounterFixture, TestCase):
    def setUp(self):
        from os import environ

        self.redis_url = environ.get("MINTY_TEST_REDIS_URL")
        if not self.redis_url:
            self.skipTest("Set MINTY_TEST_REDIS_URL to an isolated Redis instance")
        super().setUp()

    def test_real_redis_otp_challenge_is_single_use(self):
        sender, receiver, retry = Client(), Client(), Client()
        with self.settings(CACHES=redis_test_options(self.redis_url)):
            with patch("main.auth.secrets.randbelow", return_value=123456):
                result = self.post("request_otp", {"email": "new-account@example.test", "consent": True}, sender)
            self.assertEqual(result.status_code, 200, result.content)
            receiver.cookies.update(sender.cookies)
            retry.cookies.update(sender.cookies)
            self.assertEqual(self.post("verify_otp", {"code": "123456"}, receiver).status_code, 200)
            self.assertEqual(self.post("verify_otp", {"code": "123456"}, retry).status_code, 400)

    def test_real_redis_protects_export_capacity_until_stream_finishes(self):
        with self.settings(CACHES=redis_test_options(self.redis_url), MINTY_EXPORT_SLOTS=2):
            first = self.client.get(reverse("main:invoices"), {"export": "1"})
            self.assertEqual(first.status_code, 200)
            rejected = self.client.get(reverse("main:payments"), {"export": "1"})
            self.assertEqual(rejected.status_code, 503)
            self.assertIn(b"Invoice", b"".join(first.streaming_content))
            first.close()
            next_export = self.client.get(reverse("main:payments"), {"export": "1"})
            self.assertEqual(next_export.status_code, 200)
            self.assertTrue(b"".join(next_export.streaming_content))
            next_export.close()

    def test_redis_outage_returns_503_for_auth_and_leaves_pos_available(self):
        with self.settings(CACHES=redis_test_options("redis://127.0.0.1:1/0")):
            self.assertEqual(self.client.get("/authz/").status_code, 503)
            self.assertEqual(self.client.get("/readyz/").status_code, 200)
            data = {"email": "outage-test@example.test", "consent": True}
            self.assertEqual(self.post("request_otp", data, Client()).status_code, 503)
            self.assertEqual(self.post("pos_quote", self.cart()).status_code, 200)
