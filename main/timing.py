import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import perf_counter, time_ns
from uuid import uuid4

from django.conf import settings
from django.db import connection


logger = logging.getLogger("main.timing")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
INGRESS_TIMESTAMP = re.compile(r"[0-9]{19}")


@dataclass
class BillingTiming:
    sql_count: int = 0
    sql_seconds: float = 0
    locking_sql_seconds: float = 0
    transaction_count: int = 0
    transaction_seconds: float = 0
    mysql_connection_id: int | None = None
    stages_ms: dict[str, float] = field(default_factory=dict)

    def measure_query(self, execute, sql, params, many, context):
        started = perf_counter()
        locking = "FOR UPDATE" in sql.upper()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = perf_counter() - started
            self.sql_count += 1
            self.sql_seconds += elapsed
            if locking:
                self.locking_sql_seconds += elapsed
                db = context["connection"]
                if self.mysql_connection_id is None and db.vendor == "mysql":
                    thread_id = getattr(db.connection, "thread_id", None)
                    if thread_id is not None:
                        self.mysql_connection_id = thread_id()


@contextmanager
def measure_billing_transaction(request):
    """Wrap the outer atomic block so commit or rollback is included."""
    timing = getattr(request, "billing_timing", None)
    if timing is None:
        yield
        return

    started = perf_counter()
    try:
        yield
    finally:
        timing.transaction_count += 1
        timing.transaction_seconds += perf_counter() - started


@contextmanager
def measure_billing_stage(request, stage):
    timing = getattr(request, "billing_timing", None)
    if timing is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        elapsed = (perf_counter() - started) * 1000
        timing.stages_ms[stage] = timing.stages_ms.get(stage, 0.0) + elapsed


def ingress_metadata(request, started_ns):
    if not getattr(settings, "BILLING_TIMING_TRUST_INGRESS", False):
        return uuid4().hex, None

    request_id = request.headers.get("X-Request-ID", "")
    if not REQUEST_ID.fullmatch(request_id):
        return uuid4().hex, None

    timestamp = request.headers.get("X-VersaBill-Ingress-Ns", "")
    if INGRESS_TIMESTAMP.fullmatch(timestamp):
        delay = started_ns - int(timestamp)
        if 0 <= delay <= 300_000_000_000:
            return request_id, round(delay / 1_000_000, 1)
    return request_id, None


class BillingTimingMiddleware:
    dynamic_routes = {
        "invoice_print": "finance.invoice_print",
        "restaurant_advance": "kitchen.advance",
        "payment_settlement": "payment.settlement",
        "pos_receipt": "pos.receipt",
        "order_detail": "orders.detail",
    }
    routes = {
        "/main/pos/", "/main/pos/quote/", "/main/pos/checkout/", "/main/pos/products/",
        "/main/pos/drafts/save/", "/main/pos/completed/", "/main/payments/",
        "/main/invoices/", "/main/reports/", "/main/dashboard/",
        "/main/auth/otp/request/", "/main/auth/otp/verify/", "/main/auth/organisation/setup/",
        "/main/orders/", "/main/kitchen/", "/main/pos/checkout/status/", "/main/pos/drafts/recover/",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        is_contact_submit = request.path_info == "/contact/" and request.method == "POST"
        route = request.path_info
        if route.startswith(("/main/restaurant/kot/", "/main/payments/settlement/",
                             "/main/pos/receipt/", "/main/orders/", "/main/invoices/")) and route not in self.routes:
            from django.urls import Resolver404, resolve

            try:
                route = self.dynamic_routes.get(resolve(route).url_name)
            except Resolver404:
                route = None
        if route not in self.routes and route not in self.dynamic_routes.values() and not is_contact_submit:
            return self.get_response(request)

        started_ns = time_ns()
        started = perf_counter()
        request_id, ingress_to_django_ms = ingress_metadata(request, started_ns)
        timing = BillingTiming()
        request.billing_timing = timing

        with connection.execute_wrapper(timing.measure_query):
            response = self.get_response(request)

        app_ms = (perf_counter() - started) * 1000
        server_timing = [f"app;dur={app_ms:.1f}"]
        contact_breakdown = {}
        if is_contact_submit:
            for stage in ("rate_limit", "persist"):
                value = getattr(request, f"contact_{stage}_ms", None)
                if value is not None:
                    server_timing.append(f"{stage};dur={value:.1f}")
                    contact_breakdown[f"contact_{stage}_ms"] = round(value, 1)
        response["Server-Timing"] = ", ".join(server_timing)
        response["X-Request-ID"] = request_id
        if settings.BILLING_TIMING_LOG_ALL or app_ms >= 1000:
            logger.info(json.dumps({
                "request_id": request_id,
                "route": route,
                "method": request.method,
                "status": response.status_code,
                "django_started_ns": started_ns,
                "ingress_to_django_ms": ingress_to_django_ms,
                "app_ms": round(app_ms, 1),
                "sql_ms": round(timing.sql_seconds * 1000, 1),
                "locking_sql_ms": round(timing.locking_sql_seconds * 1000, 1),
                "sql_count": timing.sql_count,
                "transaction_ms": round(timing.transaction_seconds * 1000, 1),
                "transaction_count": timing.transaction_count,
                "mysql_connection_id": timing.mysql_connection_id,
                "stages_ms": {stage: round(ms, 1) for stage, ms in timing.stages_ms.items()},
                **contact_breakdown,
            }))
        if response.streaming and not response.is_async:
            original = response.streaming_content

            def timed_stream():
                completed = False
                transferred = 0
                streamed = BillingTiming()
                try:
                    with connection.execute_wrapper(streamed.measure_query):
                        for chunk in original:
                            transferred += len(chunk)
                            yield chunk
                    completed = True
                finally:
                    logger.info(json.dumps({
                        "request_id": request_id,
                        "route": route,
                        "event": "response.stream",
                        "completed": completed,
                        "bytes": transferred,
                        "sql_count": streamed.sql_count,
                        "sql_ms": round(streamed.sql_seconds * 1000, 1),
                        "app_ms": round((perf_counter() - started) * 1000, 1),
                    }))

            response.streaming_content = timed_stream()
        return response
