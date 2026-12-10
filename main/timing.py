import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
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
    routes = {
        "/main/pos/", "/main/pos/quote/", "/main/pos/checkout/", "/main/pos/products/",
        "/main/pos/drafts/save/", "/main/pos/completed/", "/main/payments/",
        "/main/invoices/", "/main/reports/", "/main/dashboard/",
        "/main/auth/otp/verify/", "/main/auth/organisation/setup/",
        "/main/orders/", "/main/kitchen/",
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        is_contact_submit = request.path_info == "/contact/" and request.method == "POST"
        if request.path_info not in self.routes and not is_contact_submit:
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
                "route": request.path_info,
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
                **contact_breakdown,
            }))
        return response
