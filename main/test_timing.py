import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from .timing import BillingTiming, BillingTimingMiddleware, measure_billing_transaction


class BillingTimingTests(SimpleTestCase):
    @override_settings(BILLING_TIMING_LOG_ALL=True, BILLING_TIMING_TRUST_INGRESS=True)
    def test_correlates_request_and_omits_payload(self):
        request = RequestFactory().post(
            "/main/pos/checkout/?buyer=private-marker",
            {"payment_payload": "private-marker"},
            HTTP_X_REQUEST_ID="a" * 32,
            HTTP_X_VERSABILL_INGRESS_NS="1796000000000000000",
        )

        def view(req):
            with measure_billing_transaction(req):
                req.billing_timing.measure_query(
                    Mock(return_value=None), "SELECT id FROM orders FOR UPDATE",
                    ("private-marker",), False,
                    {"connection": SimpleNamespace(vendor="mysql", connection=SimpleNamespace(thread_id=lambda: 7))},
                )
            return HttpResponse()

        with patch("main.timing.time_ns", return_value=1796000000010000000):
            with self.assertLogs("main.timing", level="INFO") as logs:
                response = BillingTimingMiddleware(view)(request)

        self.assertEqual(response["X-Request-ID"], "a" * 32)
        self.assertTrue(response["Server-Timing"].startswith("app;dur="))
        event = json.loads(logs.records[0].getMessage())
        self.assertEqual(event["ingress_to_django_ms"], 10)
        self.assertEqual(event["sql_count"], 1)
        self.assertEqual(event["transaction_count"], 1)
        self.assertEqual(event["mysql_connection_id"], 7)
        self.assertNotIn("private-marker", logs.output[0])

    @override_settings(BILLING_TIMING_TRUST_INGRESS=False, BILLING_TIMING_LOG_ALL=True)
    def test_client_headers_are_ignored_by_default(self):
        request = RequestFactory().get(
            "/main/reports/",
            HTTP_X_REQUEST_ID="a" * 32,
            HTTP_X_VERSABILL_INGRESS_NS="1796000000000000000",
        )
        with self.assertLogs("main.timing", level="INFO") as logs:
            response = BillingTimingMiddleware(lambda _: HttpResponse())(request)
        self.assertNotEqual(response["X-Request-ID"], "a" * 32)
        self.assertIsNone(json.loads(logs.records[0].getMessage())["ingress_to_django_ms"])

    @override_settings(BILLING_TIMING_TRUST_INGRESS=True, BILLING_TIMING_LOG_ALL=True)
    def test_malformed_id_cannot_supply_ingress_timing(self):
        request = RequestFactory().get(
            "/main/reports/",
            HTTP_X_REQUEST_ID="caller-supplied-label",
            HTTP_X_VERSABILL_INGRESS_NS="1796000000000000000",
        )
        with patch("main.timing.time_ns", return_value=1796000000010000000):
            with self.assertLogs("main.timing", level="INFO") as logs:
                response = BillingTimingMiddleware(lambda _: HttpResponse())(request)
        self.assertRegex(response["X-Request-ID"], r"^[0-9a-f]{32}$")
        self.assertIsNone(json.loads(logs.records[0].getMessage())["ingress_to_django_ms"])

    def test_transaction_scope_preserves_exception(self):
        timing = BillingTiming()
        request = SimpleNamespace(billing_timing=timing)
        with self.assertRaisesMessage(RuntimeError, "rollback"):
            with measure_billing_transaction(request):
                raise RuntimeError("rollback")
        self.assertEqual(timing.transaction_count, 1)
        self.assertGreaterEqual(timing.transaction_seconds, 0)

    def test_non_billing_route_has_no_timing_headers(self):
        request = RequestFactory().get("/")
        response = BillingTimingMiddleware(lambda _: HttpResponse())(request)
        self.assertNotIn("X-Request-ID", response)
        self.assertNotIn("Server-Timing", response)
